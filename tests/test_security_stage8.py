"""Stage 8: plaintext tokens, the CSV store without a database and SMTP password keys."""
from __future__ import annotations

import base64
import contextlib
import csv
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
import hashlib
import io
import json
from pathlib import Path
import threading
import time

from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography.fernet import Fernet
import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

import manage
from models import Base, Form, FormSubmission, ParticipantAccessToken, SystemMailSettings
from services import nextcloud_storage
from services.access_token_service import AccessTokenService
from services.csv_safety import csv_safe
from services.mail_settings_service import MailSettingsService
from repositories.submission_repository import CsvSubmissionRepository
from test_admin_panel import admin_app, admin_client, admin_csrf, create_form, create_user, login  # noqa: F401
from services.nextcloud_storage import NextcloudStorage, NextcloudStorageError, StorageConflictError

CLEAR = Path("migrations/pending/20261224_0058_clear_plaintext_participant_tokens.py")


def run_clear(engine, name="upgrade"):
    namespace: dict = {}
    exec(compile(CLEAR.read_text(encoding="utf-8"), str(CLEAR), "exec"), namespace)
    with engine.begin() as connection:
        namespace["op"] = Operations(MigrationContext.configure(connection))
        namespace[name]()


# --- SEC-021 ---

def test_clearing_plaintext_tokens_keeps_live_links_and_every_refusal(tmp_path, monkeypatch):
    monkeypatch.setenv("PARTICIPANT_TOKEN_TTL_DAYS", "90")
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'clear.db'}")
    Base.metadata.create_all(engine)
    now = datetime.now(timezone.utc)
    digest = lambda raw: hashlib.sha256(raw.encode()).hexdigest()  # noqa: E731
    with Session(engine) as db:
        def add(name, *, age=1, **row):
            item = FormSubmission(submission_id=name, form_slug="f", access_token=f"token-{name}",
                                  created_at=now - timedelta(days=age))
            db.add(item)
            db.flush()
            if row:
                db.add(ParticipantAccessToken(submission_id=item.id, token_hash=digest(f"token-{name}"),
                                              purpose="legacy", **row))
        add("live", expires_at=now + timedelta(days=5))
        add("expired", expires_at=now - timedelta(days=1))
        add("revoked", expires_at=now + timedelta(days=5), revoked_at=now)
        add("no-digest")             # written by an older application version
        add("no-digest-old", age=200)
        db.add_all([FormSubmission(submission_id=f"bulk-{i}", form_slug="f", access_token=f"bulk-token-{i}")
                    for i in range(1100)])
        db.commit()
    service = AccessTokenService(session_factory=sessionmaker(engine), ttl_days=90)
    names = ["live", "expired", "revoked", "no-digest", "no-digest-old", "bulk-0", "bulk-1099"]

    def access():
        token = lambda name: name.replace("bulk-", "bulk-token-") if name.startswith("bulk") else f"token-{name}"  # noqa: E731
        return [service.verify_required_token(name, token(name)) for name in names]

    before = access()
    assert before == [True, False, False, True, False, True, True]
    run_clear(engine)
    assert access() == before
    run_clear(engine)  # A second run changes nothing.
    with engine.connect() as connection:
        assert connection.scalar(sa.text("SELECT COUNT(*) FROM form_submissions WHERE access_token <> ''")) == 0
        assert connection.scalar(sa.text("SELECT COUNT(*) FROM participant_access_tokens")) == 1105
    assert not service.verify_required_token("live", "") and not service.verify_required_token("live", "token-revoked")
    run_clear(engine, "downgrade")
    with engine.connect() as connection:
        assert connection.scalar(sa.text("SELECT COUNT(*) FROM form_submissions WHERE access_token <> ''")) == 0
    # Once the column is empty, old digests can be purged without reopening a link.
    service.purge(retention_days=0)
    assert access() == [True, False, False, True, False, True, True]
    engine.dispose()


def test_clearing_migration_is_not_picked_up_by_upgrade_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    assert ScriptDirectory.from_config(Config("alembic.ini")).get_heads() == ["20261228_0060"]


@pytest.mark.parametrize("created_at, accepted", [
    (datetime.now().strftime("%d.%m.%Y"), True), ("01.01.2020", False), ("2020-01-01T00:00:00+00:00", False),
    ("", True)])
def test_token_expires_without_a_database(created_at, accepted):
    row = {"submission_id": "s", "access_token": "secret", "created_at": created_at}
    service = AccessTokenService(ttl_days=90)
    assert service.verify_required_token(row, "secret") is accepted
    assert not service.verify_required_token(row, "other")


# --- Admin sessions and access ---

def test_copied_cookie_stops_working_after_logout(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    stolen = admin_app.test_client()
    cookie = admin_client.get_cookie("session")
    stolen.set_cookie("session", cookie.value)
    assert stolen.get("/admin/dashboard").status_code == 200
    admin_client.post("/admin/logout", data={"csrf_token": admin_csrf(admin_client)})
    assert stolen.get("/admin/dashboard").status_code == 302
    login(admin_client)
    assert admin_client.get("/admin/dashboard").status_code == 200


def test_audit_retry_does_not_reveal_foreign_submissions(admin_app, admin_client):  # noqa: F811
    create_user(admin_app, email="u@example.com", role="form_manager")
    form_id = create_form(admin_app, slug="foreign", name="Foreign")
    public_id = admin_app.extensions["services"].submission_repository.create(
        {"submission_id": "s1", "form_slug": "foreign"})
    pk = admin_app.extensions["services"].submission_repository.get_by_id(public_id)["id"]
    login(admin_client, "u@example.com")
    for target in (pk, pk + 1000):
        response = admin_client.post(f"/admin/forms/{form_id}/submissions/{target}/retry-audit",
                                     data={"csrf_token": admin_csrf(admin_client)})
        assert response.status_code == 403


def test_wrong_addresses_are_not_server_errors(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    form_id = create_form(admin_app)
    login(admin_client)
    base = f"/admin/forms/{form_id}/training-management/none/tests/comparison"
    paths = [base, f"{base}.csv", "/downloads/pdfs/sample_form/file.exe?token=x",
             "/downloads/signed/sample_form/file.exe?token=x"]
    assert [admin_client.get(path).status_code for path in paths] == [404] * 4


# --- Content-Security-Policy ---

def _directives(response):
    return dict(part.strip().split(" ", 1) for part in response.headers["Content-Security-Policy"].split(";"))


def test_every_html_page_has_a_nonce_based_policy(client, app):
    first, second = client.get("/form/formularz_zgloszeniowy"), client.get("/form/formularz_zgloszeniowy")
    policy = _directives(first)
    nonce = policy["script-src"].split("'nonce-")[1].rstrip("'")
    html = first.get_data(as_text=True)
    assert f'<script nonce="{nonce}">' in html and nonce not in second.get_data(as_text=True)
    assert all("unsafe" not in policy[name] for name in ("script-src", "default-src", "style-src"))
    assert policy["object-src"] == policy["base-uri"] == "'none'" and policy["frame-ancestors"] == "'self'"
    for path in ("/", "/kontakt", "/robots.txt", "/admin/"):
        assert "nonce-" in client.get(path).headers["Content-Security-Policy"]
    assert "Content-Security-Policy" not in client.get("/live").headers
    app.config["CSP_REPORT_ONLY"] = True
    response = client.get("/")
    assert "Content-Security-Policy-Report-Only" in response.headers and "Content-Security-Policy" not in response.headers


def test_panel_policy_is_as_narrow_as_the_page_allows(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    admin_app.config["TRUSTED_HOSTS"] = ["localhost", ".example.pl", "bad host; script-src *"]
    page = _directives(admin_client.get("/admin/dashboard"))
    assert page["style-src"] == "'self'" and page["style-src-attr"] == "'unsafe-inline'"
    assert page["img-src"] == "'self' data: https://localhost https://*.example.pl"
    assert page["frame-src"] == "'self'" and "unsafe" not in page["script-src"] and "bad" not in str(page)
    preview = _directives(admin_client.get("/admin/mail-settings/layout"))
    assert preview["style-src"] == "'self' 'unsafe-inline'" and preview["img-src"] == page["img-src"]


def test_previews_ask_for_their_own_styles():
    for path in Path("templates/admin").rglob("*.html"):
        text = path.read_text(encoding="utf-8")
        if path.name not in {"_form_canvas.html", "appearance.html"}:  # these previews only link style sheets
            assert text.count("<iframe") == text.count("{{ csp_allow_previews() }}<iframe"), path


def test_templates_have_no_inline_code_the_policy_would_block():
    import re

    pages = [path for path in Path("templates").rglob("*.html")
             if path.name not in {"pdf_template.html", "declaration_template.html"}]  # rendered to PDF only
    for path in pages:
        text = path.read_text(encoding="utf-8")
        for tag in re.findall(r"<script\b[^>]*>", text):
            assert "nonce=" in tag or "src=" in tag or "application/json" in tag, f"{path}: {tag}"
        assert not re.search(r"<[a-z][^>]*\son[a-z]+\s*=\s*[\"']", text), path
        assert "javascript:" not in text, path


# --- SEC-022 ---

class MemoryStorage(NextcloudStorage):
    """The real storage class over an in-memory WebDAV server with ETags."""

    def __init__(self, files=None, *, etags=True):
        super().__init__(base_url="https://cloud.example", username="u", app_password="p")
        self.files = {path: text.encode() if isinstance(text, str) else text for path, text in (files or {}).items()}
        self.etags, self.fail_on, self.before_put, self.lock = etags, "", None, threading.Lock()
        self.directories, self.shared = {}, False  # path -> creation time

    def ensure_form_output_structure(self, slug):
        pass

    def list_form_files(self):
        return ["f.json"]

    def text(self, path):
        return self.files[path].decode("utf-8-sig")

    def _request(self, method, path, headers=None, data=b""):
        headers = headers or {}
        response = requests.Response()
        response.headers["Content-Type"] = "text/csv"  # no charset: requests alone would assume Latin-1
        if method == "PUT" and self.before_put:
            hook, self.before_put = self.before_put, None
            hook(path)
        if method in ("MKCOL", "PROPFIND") or path in self.directories:
            return self._directory_request(method, path, response)
        with self.lock:
            current = self.files.get(path)
            etag = f'"{hashlib.md5(current).hexdigest()}"' if current is not None else None  # noqa: S324
            if method == "GET":
                response.status_code, response._content = (200, current) if current is not None else (404, b"")
                if etag and self.etags:
                    response.headers["ETag"] = f'{etag[:-1]}-gzip"'
            elif self.fail_on and path.endswith(self.fail_on):
                response.status_code = 500
            elif (headers.get("If-None-Match") == "*" and current is not None) or headers.get("If-Match", etag) != etag:
                response.status_code = 412
            elif method == "PUT":
                self.files[path] = data
                response.status_code = 201 if current is None else 204
            else:
                self.files.pop(path, None)
                response.status_code = 204
        return response


    def _directory_request(self, method, path, response):
        with self.lock:
            if method == "MKCOL":
                response.status_code = 405 if path in self.directories else 201
                self.directories.setdefault(path, time.time())
            elif method == "DELETE":
                response.status_code = 204 if self.directories.pop(path, None) else 404
            elif path in self.directories:
                response.status_code = 207
                response.headers["Date"] = formatdate(time.time(), usegmt=True)
                share = "<o:share-type>3</o:share-type>" if self.shared else ""
                response._content = (
                    '<d:multistatus xmlns:d="DAV:" xmlns:o="http://owncloud.org/ns"><d:getlastmodified>'
                    f"{formatdate(self.directories[path], usegmt=True)}</d:getlastmodified>{share}</d:multistatus>").encode()
            else:
                response.status_code = 404
        return response


CSV_PATH, SOURCE_PATH = "output/f/dane.csv", "output/f/dane.source.json"
VALUES = {"submission_id": "s1", "phone": "+48 600 100 200", "note": "=1+2", "text": 'a,"b"\nżółć', "empty": ""}


def test_new_form_keeps_original_values_and_exports_safe_cells():
    storage = MemoryStorage()
    storage.append_csv_row("f", VALUES)
    storage.append_csv_row("f", {"submission_id": "s2", "=cmd()": "\u200b@SUM(A1)", "none": None})
    assert storage.update_csv_row_by_submission_id("f", "s1", {"status": "-1"})
    assert not storage.update_csv_row_by_submission_id("f", "unknown", {"status": "x"})
    rows = storage.read_csv_rows("f")
    assert rows[0] == {**VALUES, "=cmd()": "", "none": "", "status": "-1"}
    assert rows[1]["=cmd()"] == "\u200b@SUM(A1)"
    table = list(csv.reader(io.StringIO(storage.text(CSV_PATH))))
    assert all(cell == csv_safe(cell) for line in table for cell in line)
    assert "'=1+2" in table[1] and "'+48 600 100 200" in table[1] and "'=cmd()" in table[0]


LOCK_PATH = "output/f/.dane.lock"


@pytest.fixture
def separate_servers(monkeypatch):
    """No shared TEMP_DIR: only the lock in Nextcloud is left."""
    monkeypatch.setattr(nextcloud_storage, "exclusive_lock", lambda *_a, **_k: contextlib.nullcontext())


def test_servers_without_shared_disk_lose_no_rows(separate_servers):
    storage = MemoryStorage(etags=False)
    threads = [threading.Thread(target=storage.append_csv_row, args=("f", {"submission_id": f"t{i}"})) for i in range(8)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert sorted(row["submission_id"] for row in storage.read_csv_rows("f")) == [f"t{i}" for i in range(8)]
    assert not storage.directories  # released


def test_abandoned_server_lock_is_taken_over_but_a_fresh_one_is_not(separate_servers, monkeypatch):
    storage = MemoryStorage()
    storage.directories[LOCK_PATH] = time.time() - nextcloud_storage.LOCK_STALE_SECONDS - 5
    storage.append_csv_row("f", {"submission_id": "a"})
    assert storage.read_csv_rows("f") and not storage.directories
    monkeypatch.setattr(nextcloud_storage, "LOCK_WAIT_SECONDS", 0.5)
    storage.directories[LOCK_PATH] = time.time()
    with pytest.raises(NextcloudStorageError, match="busy"):
        storage.append_csv_row("f", {"submission_id": "b"})
    # Another server is just taking the lock over: leave both directories alone.
    storage.directories = {LOCK_PATH: 0.0, f"{LOCK_PATH}.takeover": time.time()}
    with pytest.raises(NextcloudStorageError, match="busy"):
        storage.append_csv_row("f", {"submission_id": "b"})
    assert set(storage.directories) == {LOCK_PATH, f"{LOCK_PATH}.takeover"}
    assert len(storage.read_csv_rows("f")) == 1


def test_no_write_after_the_lock_lease_has_run_out(monkeypatch):
    assert nextcloud_storage.LOCK_WRITE_SECONDS + MemoryStorage().timeout < nextcloud_storage.LOCK_STALE_SECONDS
    monkeypatch.setattr(nextcloud_storage, "LOCK_WRITE_SECONDS", -1)
    storage = MemoryStorage()
    with pytest.raises(NextcloudStorageError, match="expired"):
        storage.append_csv_row("f", {"submission_id": "a"})
    assert not storage.files and not storage.directories


def test_raw_backup_is_kept_apart_and_refused_in_a_shared_directory():
    raw = "submission_id,note\r\ns1,=1+2\r\n"
    storage = MemoryStorage({CSV_PATH: raw})
    storage.shared = True
    with pytest.raises(NextcloudStorageError, match="shared"):
        storage.split_csv_store("f", dry_run=False)
    assert storage.files == {CSV_PATH: raw.encode()}
    storage.shared = False
    assert storage.split_csv_store("f", dry_run=False) == "converted"
    assert [path.rsplit("/", 1)[0] for path in backups(storage)] == ["formularze-kopie-csv/f"]


def backups(storage):
    return [path for path in storage.files if ".backup-" in path]


def test_existing_csv_is_never_converted_without_the_command(capsys):
    raw = "submission_id,note,access_token\r\ns1,=1+2 zażółć,tajny\r\n"
    storage = MemoryStorage({CSV_PATH: raw})
    assert storage.read_csv_rows("f") == [{"submission_id": "s1", "note": "=1+2 zażółć", "access_token": "tajny"}]
    storage.append_csv_row("f", {"submission_id": "s2", "note": "+3"})
    assert SOURCE_PATH not in storage.files and "s2,+3" in storage.text(CSV_PATH)
    before = dict(storage.files)
    assert manage.split_csv_stores(storage) == 0
    assert storage.files == before and "--confirm" in capsys.readouterr().out
    rows = storage.read_csv_rows("f")
    assert manage.split_csv_stores(storage, confirm=True) == 0
    assert storage.read_csv_rows("f") == rows
    assert [storage.files[path] for path in backups(storage)] == [before[CSV_PATH]]
    export = storage.files[CSV_PATH]
    assert export.startswith(b"\xef\xbb\xbf") and "'=1+2 zażółć" in export.decode("utf-8-sig")
    assert b"tajny" not in export and b"access_token" not in export  # no credentials in a spreadsheet
    after = dict(storage.files)
    assert storage.split_csv_store("f", dry_run=False) == "already"
    assert storage.files == after


@pytest.mark.parametrize("failing", [".source.json", "dane.csv", ".backup"])
def test_interrupted_split_keeps_the_data_and_can_be_repeated(failing):
    raw = "submission_id,note\r\ns1,=1\r\n"
    storage = MemoryStorage({CSV_PATH: raw})
    real = storage._request

    def broken(method, path, **kwargs):
        if method == "PUT" and failing in path:
            raise NextcloudStorageError("offline")
        return real(method, path, **kwargs)

    storage._request = broken
    assert manage.split_csv_stores(storage, confirm=True) == 1
    storage._request = real
    assert storage.read_csv_rows("f") == [{"submission_id": "s1", "note": "=1"}]
    assert storage.text(CSV_PATH) == raw
    assert manage.split_csv_stores(storage, confirm=True) == 0
    assert storage.read_csv_rows("f") == [{"submission_id": "s1", "note": "=1"}]
    assert "'=1" in storage.text(CSV_PATH) and SOURCE_PATH in storage.files


def test_split_backs_off_when_the_csv_changes_meanwhile():
    storage = MemoryStorage({CSV_PATH: "submission_id\r\ns1\r\n"})
    storage_put = storage._request

    def late_writer(method, path, **kwargs):
        response = storage_put(method, path, **kwargs)
        if method == "PUT" and path == SOURCE_PATH:
            storage.files[CSV_PATH] += b"s2\r\n"
        return response

    storage._request = late_writer
    with pytest.raises(StorageConflictError):
        storage.split_csv_store("f", dry_run=False)
    assert SOURCE_PATH not in storage.files
    assert [row["submission_id"] for row in storage.read_csv_rows("f")] == ["s1", "s2"]


def test_split_refuses_unclear_files():
    for content in (b"submission_id\r\ns1,surplus\r\n", b"a,a\r\n1,2\r\n", "imię\r\nŻaneta\r\n".encode("cp1250")):
        storage = MemoryStorage({CSV_PATH: content})
        assert manage.split_csv_stores(storage, confirm=True) == 1
        assert storage.files == {CSV_PATH: content}


def test_failures_do_not_lose_or_alter_data():
    storage = MemoryStorage()
    storage.fail_on = "dane.csv"
    storage.append_csv_row("f", VALUES)  # Data saved, only the export is missing.
    assert storage.read_csv_rows("f") == [VALUES]
    storage.files[SOURCE_PATH] = b"{broken"
    with pytest.raises(NextcloudStorageError):
        storage.append_csv_row("f", {"submission_id": "s2"})
    assert storage.files[SOURCE_PATH] == b"{broken"


@pytest.mark.parametrize("files", [{}, {CSV_PATH: "submission_id\r\ns0\r\n"}])
def test_parallel_writes_keep_every_row(files):
    storage = MemoryStorage(files)
    # A writer outside this deployment (no shared lock): the stale write is refused and repeated.
    storage.before_put = lambda _path: storage._change_rows_locked(
        "f", lambda rows: rows.append({"submission_id": "inner"}) or ["submission_id"])
    storage.append_csv_row("f", {"submission_id": "outer"})
    threads = [threading.Thread(target=storage.append_csv_row, args=("f", {"submission_id": f"t{i}"})) for i in range(8)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    ids = [row["submission_id"] for row in storage.read_csv_rows("f")]
    assert sorted(ids) == sorted(["inner", "outer", *(f"t{i}" for i in range(8))] + (["s0"] if files else []))


# --- SEC-021 without a database ---

def row_service(storage, **kwargs):
    return AccessTokenService(row_store=CsvSubmissionRepository(storage, ["f"]), **kwargs)


def test_tokens_without_a_database_are_digests_that_expire_rotate_and_revoke(capsys):
    storage = MemoryStorage()
    service = row_service(storage, ttl_days=90)
    raw, tokens = service.new_row_tokens(purpose="submission")
    storage.append_csv_row("f", {"submission_id": "s1", "access_token": "", "access_tokens": tokens})
    storage.append_csv_row("f", {"submission_id": "s2", "access_token": ""})
    second, expired = service.issue({"submission_id": "s1"}), service.issue({"submission_id": "s1"}, ttl_days=1)
    row = {"submission_id": "s1"}
    assert all(service.verify_required_token(row, token) for token in (raw, second, expired))
    assert not service.verify_required_token({"submission_id": "s2"}, raw)
    stored = b"".join(storage.files.values()).decode()
    assert all(token not in stored for token in (raw, second, expired))

    def age(stored_row):
        entries = json.loads(stored_row["access_tokens"])
        entries[-1]["e"] = "2020-01-01T00:00:00+00:00"
        return {"access_tokens": json.dumps(entries)}

    storage.mutate_csv_row("f", "s1", age)
    assert not service.verify_required_token(row, expired) and service.verify_required_token(row, raw)
    for _ in range(15):
        service.issue(row, purpose="admin_view")
    assert len(json.loads(storage.read_csv_rows("f")[0]["access_tokens"])) == 12  # 2 live links + newest 10 views
    assert manage.revoke_participant_links("s1", storage) == 0
    assert not service.verify_required_token(row, raw) and not service.verify_required_token(row, second)
    fresh = service.issue(row)
    assert service.verify_required_token(row, fresh) and not service.verify_required_token(row, raw)
    assert manage.revoke_participant_links("unknown", storage) == 1
    assert raw not in capsys.readouterr().out


def test_links_of_existing_rows_keep_working_until_revoked():
    today = datetime.now().strftime("%d.%m.%Y")
    storage = MemoryStorage({CSV_PATH: f"submission_id,access_token,created_at\r\ns1,stary,{today}\r\nold,dawny,01.01.2020\r\n"})
    service = row_service(storage)
    row = {"submission_id": "s1"}
    assert service.verify_required_token(row, "stary")
    assert not service.verify_required_token({"submission_id": "old"}, "dawny")
    new = service.issue(row)
    assert service.verify_required_token(row, "stary") and service.verify_required_token(row, new)
    service.revoke(row)
    # The caller's stale copy with the plaintext token does not bring it back.
    assert not service.verify_required_token({**row, "access_token": "stary"}, "stary")
    assert not service.verify_required_token(row, new) and b"stary" not in storage.files[CSV_PATH]


def test_parallel_token_issue_loses_no_token_even_without_etags():
    storage = MemoryStorage({CSV_PATH: "submission_id\r\ns1\r\n"}, etags=False)
    service, row, tokens = row_service(storage), {"submission_id": "s1"}, []
    threads = [threading.Thread(target=lambda: tokens.append(service.issue(row))) for _ in range(8)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert len(tokens) == 8 and all(service.verify_required_token(row, token) for token in tokens)


def test_token_checks_around_the_clearing_migration(tmp_path, capsys):
    url = f"sqlite:///{tmp_path / 'check.db'}"
    engine = sa.create_engine(url)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([FormSubmission(submission_id=name, form_slug="f", access_token=token)
                    for name, token in (("a", "jawny-a"), ("b", ""), ("c", "wspolny"), ("d", "wspolny"))])
        db.execute(sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32))"))
        db.execute(sa.text("INSERT INTO alembic_version VALUES ('20261228_0060')"))
        db.commit()
    assert manage.check_participant_tokens(url) == 1  # shared token is reported
    assert "bez skrótu (uzupełni je migracja): 2" in capsys.readouterr().out
    with engine.begin() as connection:
        connection.execute(sa.text("UPDATE form_submissions SET access_token = 'inny' WHERE submission_id = 'd'"))
    assert manage.check_participant_tokens(url) == 0
    assert manage.check_participant_tokens(url, after=True) == 1
    run_clear(engine)
    with engine.begin() as connection:
        connection.execute(sa.text("UPDATE alembic_version SET version_num = '20261224_0058'"))
    assert manage.check_participant_tokens(url, after=True) == 0
    output = capsys.readouterr().out
    assert "jawny" not in output and "inny" not in output
    engine.dispose()


@pytest.mark.parametrize("value", ["=1", "+1", "-1", "@x", " \t=1", "\ufeff=1", "\u00a0=1", "\uff1d1", "\tx", "\rx"])
def test_csv_safe_neutralises_formulas(value):
    assert csv_safe(value) == "'" + value
    assert csv_safe("a=1") == "a=1" and csv_safe(None) == "" and csv_safe(5) == "5"


# --- SEC-023 ---

def test_smtp_passwords_move_to_the_dedicated_key_and_survive_a_new_secret_key(tmp_path, monkeypatch, capsys, caplog):
    from config import Config

    url = f"sqlite:///{tmp_path / 'mail.db'}"
    engine = sa.create_engine(url)
    Base.metadata.create_all(engine)
    old, first, second = MailSettingsService("old-secret"), *(Fernet.generate_key().decode() for _ in range(2))
    with Session(engine) as db:
        db.add_all([
            Form(slug="a", name="A", smtp_password_encrypted=old.encrypt_password("haslo-a")),
            Form(slug="b", name="B", smtp_password_encrypted="nie-do-odczytania"), Form(slug="c", name="C"),
            SystemMailSettings(smtp_config={}, layout_config={}, smtp_password_encrypted=old.encrypt_password("haslo-s"))])
        db.commit()

    def stored():
        with Session(engine) as db:
            return [db.scalars(sa.select(Form.smtp_password_encrypted).order_by(Form.slug)).all(),
                    db.scalars(sa.select(SystemMailSettings.smtp_password_encrypted)).all()]

    monkeypatch.setattr(Config, "SECRET_KEY", "old-secret")
    monkeypatch.setattr(Config, "MAIL_ENCRYPTION_KEYS", "")
    before = stored()
    assert manage.reencrypt_mail_passwords(url) == 2
    monkeypatch.setattr(Config, "MAIL_ENCRYPTION_KEYS", first)
    assert manage.reencrypt_mail_passwords(url, dry_run=True) == 1  # one unreadable password
    assert stored() == before
    manage.reencrypt_mail_passwords(url)
    monkeypatch.setattr(Config, "MAIL_ENCRYPTION_KEYS", f"{second},{first}")
    manage.reencrypt_mail_passwords(url)
    (form_a, form_b, form_c), (system,) = stored()
    assert (form_b, form_c) == ("nie-do-odczytania", None)
    fresh = MailSettingsService("new-secret", second)  # both the first key and SECRET_KEY are gone
    assert (fresh.decrypt_password(form_a), fresh.decrypt_password(system)) == ("haslo-a", "haslo-s")
    assert fresh.decrypt_password(form_b) == "" and "smtp_password_undecryptable" in caplog.text
    output = capsys.readouterr()
    for secret in ("haslo", first, second, "old-secret", form_a):
        assert secret not in output.out + output.err + caplog.text
    engine.dispose()


def test_production_needs_an_independent_key_to_save_a_password():
    service = MailSettingsService("s" * 40, require_dedicated_key=True)
    assert not service.can_save_password
    with pytest.raises(RuntimeError, match="MAIL_ENCRYPTION_KEYS"):
        service.encrypt_password("haslo")
    assert service.system_smtp_errors({"system_smtp_password": "haslo"})
    saved = MailSettingsService("s" * 40).encrypt_password("haslo")
    assert service.decrypt_password(saved) == "haslo"  # what is stored keeps working
    derived = base64.urlsafe_b64encode(hashlib.sha256(b"s" * 40).digest()).decode()
    for keys in (derived, "not-a-key", f"{Fernet.generate_key().decode()},{derived}"):
        with pytest.raises(RuntimeError) as error:
            MailSettingsService("s" * 40, keys)
        assert keys not in str(error.value) and derived not in str(error.value)
