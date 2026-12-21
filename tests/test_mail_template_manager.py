"""Centrum wiadomości systemowych: źródła, walidacja, wersje, podgląd, import/eksport, wysyłka testowa.

Izolowana baza SQLite z fixture ``admin_app``; SMTP zastąpiony atrapą, bez rzeczywistej poczty.
"""
from __future__ import annotations

import importlib
import io
import json
import zipfile

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, inspect
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.schema import CreateTable

from database import create_session_factory
from models import EmailLog, Form, FormSubmission, MailTemplate, PlatformMailTemplate, PlatformMailTemplateVersion
from services.mail_layout_preview_service import sample_mail_context
from services.mail_template_service import import_mail_template_zip, MailImportError, sanitize_content_html
from services.mail_template_validation import summary, validate_template
from services.platform_mail_versions import PlatformMailVersionService, VersionConflict, diff_tokens
from services.system_mail_catalog import describe_source, filter_items
from services.system_mail_registry import SYSTEM_MAIL_BY_ID, SYSTEM_MAIL_TYPES, load_default_template
from tests.test_admin_panel import admin_app, admin_client, admin_csrf, create_form, create_user, login  # noqa: F401

BASE = "/admin/mail-settings/system-templates/"


def codes(issues):
    return {(item.level, item.code) for item in issues}


def factory(app):
    return create_session_factory(app.config["DATABASE_URL"])


def counts(app):
    with factory(app)() as db:
        return (db.query(PlatformMailTemplate).count(), db.query(PlatformMailTemplateVersion).count(),
                db.query(EmailLog).count(), db.query(FormSubmission).count(), db.query(MailTemplate).count())


@pytest.fixture()
def editor(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    token = admin_csrf(admin_client)

    def post(path, **data):
        return admin_client.post(BASE + path, data={"csrf_token": token, **data})

    post.token = token
    return post


# ---------- walidacja ----------

def test_validator_accepts_every_default_and_reports_real_problems():
    for mail_type in SYSTEM_MAIL_TYPES:
        default = load_default_template(mail_type.id)
        result = validate_template(mail_type.id, subject=default.subject, html_body=default.html_body, text_body=default.text_body,
                                   contexts=[sample_mail_context(mail_type.id, default)])
        assert [item for item in result if item.level == "error"] == [], mail_type.id
    issues = validate_template("form_draft_resume", subject="Temat\r\nBcc: x@example.test", text_body="",
                               html_body='<p>{% if draft_expires_at %}x</p><a href="javascript:alert(1)">a</a>')
    assert {("error", "newline"), ("error", "syntax"), ("error", "text_body") if False else ("error", "required"),
            ("error", "link_scheme")} <= codes(issues)
    issues = validate_template("form_draft_resume", subject="T", text_body="t", html_body="<p>{{ draft_expires_at|nieznany }}</p>")
    assert ("error", "filter") in codes(issues)
    issues = validate_template("form_draft_resume", subject="T", text_body="t", html_body="<p>{{ obca_zmienna }} {{ range(10) }}</p>")
    assert {("warning", "unknown_variable"), ("error", "call")} <= codes(issues)
    issues = validate_template("form_draft_resume", subject="T", text_body="t", html_body="<p>{{ obca_zmienna }}</p>")
    assert {("warning", "unknown_variable"), ("error", "required_link")} <= codes(issues)
    # Opcjonalna zmienna bez wartości nie jest błędem; warunek jest sprawdzany na prawdziwym kontekście.
    default = load_default_template("agreement_signed_by_office")
    minimal = sample_mail_context("agreement_signed_by_office", default, scenario="minimal")
    assert not [item for item in validate_template("agreement_signed_by_office", subject=default.subject, html_body=default.html_body,
                                                   text_body=default.text_body, contexts=[minimal]) if item.level == "error"]


def test_validator_blocks_template_injection_and_foreign_images():
    issues = validate_template("submission_received", subject="T", text_body="t",
                               html_body="<p>{{ ''.__class__.__mro__ }}{% include 'admin/base.html' %}<img src='https://tracker.test/p.gif'></p>")
    assert {("error", "tag"), ("error", "image_source")} <= codes(issues)
    html = sanitize_content_html('<a href=" java\tscript:alert(1)">a</a><a href="data:text/html,x">b</a><a href="{{ status_url }}">c</a>'
                                 '<img src="https://tracker.test/p.gif" alt="x"><img src="https://app.test/assets/logos/2/l.png" alt="Logo">'
                                 '<p onclick="x()">{% if a == "b" %}t{% endif %}</p>')
    assert "javascript" not in html and "data:" not in html and 'href="{{ status_url }}"' in html
    assert "tracker.test" not in html and 'src="https://app.test/assets/logos/2/l.png"' in html
    assert "onclick" not in html and '{% if a == "b" %}' in html


# ---------- źródło treści i błąd pustego wpisu ----------

def test_smtp_page_no_longer_creates_an_empty_override(admin_app, admin_client, editor):  # noqa: F811
    admin_client.post("/admin/mail-settings", data={"csrf_token": editor.token, "system_smtp_host": "smtp.example.test",
                                                     "template_subject": "", "template_html_body": "", "template_text_body": ""})
    with factory(admin_app)() as db:
        assert db.query(PlatformMailTemplate).count() == 0
        dispatcher = admin_app.extensions["services"].mail_dispatch_service
        assert dispatcher.resolve_system_template(db, event_type="submission_received").subject == load_default_template("submission_received").subject
    page = admin_client.get(BASE + "submission_received").get_data(as_text=True)
    assert load_default_template("submission_received").subject in page and "Szablon domyślny" in page
    # Zmiana na stronie SMTP trafia do historii wersji.
    admin_client.post("/admin/mail-settings", data={"csrf_token": editor.token, "system_smtp_host": "smtp.example.test",
                                                     "template_subject": "Mamy zgłoszenie", "template_html_body": "<p>Dziękujemy</p>",
                                                     "template_text_body": "Dziękujemy", "template_is_active": "on"})
    with factory(admin_app)() as db:
        version = db.query(PlatformMailTemplateVersion).one()
        assert (version.status, version.source, version.subject) == ("active", "smtp_page", "Mamy zgłoszenie")


def test_empty_required_override_is_reported_as_a_real_error(admin_app, admin_client, editor):  # noqa: F811
    with factory(admin_app)() as db:
        db.add(PlatformMailTemplate(template_type="submission_received", name="Potwierdzenie", subject="", html_body="", text_body="", is_active=False))
        db.commit()
    before = counts(admin_app)
    page = admin_client.get(BASE + "submission_received").get_data(as_text=True)
    assert "Potwierdzenia nie są wysyłane" in page and "pusty temat" in page
    listing = admin_client.get("/admin/mail-settings/system-templates?state=blocked").get_data(as_text=True)
    assert "Potwierdzenie otrzymania zgłoszenia" in listing and "Nie jest wysyłana" in listing
    assert counts(admin_app) == before, "otwarcie edytora i listy niczego nie zapisuje"
    with factory(admin_app)() as db:
        info = describe_source(SYSTEM_MAIL_BY_ID["submission_received"], db.query(PlatformMailTemplate).one())
        assert (info.source, info.state, info.sendable) == ("custom", "blocked", False)


def test_list_statistics_search_filters_and_sorting(admin_app, admin_client, editor):  # noqa: F811
    page = admin_client.get("/admin/mail-settings/system-templates").get_data(as_text=True)
    assert "Brak aktywnego wpisu w bazie" not in page
    assert f"<p class=\"mtm-summary\">{len(SYSTEM_MAIL_TYPES)} wiadomości · " in page
    editor("agreement_rejected_by_office", action="save", subject="Decyzja {{ submission_id }}",
           html_body="<p>Uzasadnienie: {{ agreement_decision_reason }}</p>", text_body="Uzasadnienie")
    custom = admin_client.get("/admin/mail-settings/system-templates?source=custom").get_data(as_text=True)
    assert "Decyzja dotycząca podpisanej umowy" in custom and "Umowa podpisana przez urząd" not in custom
    assert "Temat: Decyzja [Publiczny numer zgłoszenia]" in custom
    found = admin_client.get("/admin/mail-settings/system-templates?q=ankiet").get_data(as_text=True)
    assert "Zaproszenie do ankiety szkoleniowej" in found and "Nowe zgłoszenie" not in found
    with factory(admin_app)() as db:
        from services.system_mail_catalog import catalog
        items = catalog(db)
    shown, applied = filter_items(items, {"category": "Szkolenia", "recipient": "participant", "sort": "name"})
    assert [item["id"] for item in shown] == ["training_attendance_invitation", "training_survey_invitation"]
    # Filtry wracają z edytora: link edycji i „Powrót do listy” je przenoszą.
    page = admin_client.get("/admin/mail-settings/system-templates?category=Umowy").get_data(as_text=True)
    assert "agreement_signed_by_office?category=Umowy" in page
    assert "?category=Umowy" in admin_client.get(BASE + "agreement_signed_by_office?category=Umowy").get_data(as_text=True)


# ---------- wersje ----------

def test_draft_does_not_change_sent_mail_and_activation_is_atomic(admin_app, admin_client, editor):  # noqa: F811
    path = "auto_rejected_by_condition"
    default_subject = load_default_template(path).subject
    response = editor(path + "/draft", base_revision="0", subject="Nowy {{ submission_id }}",
                      html_body="<p>Powód: {{ qualification_message }}</p>", text_body="Powód")
    assert response.status_code == 200 and response.json["draft"]["status"] == "draft"
    with factory(admin_app)() as db:
        dispatcher = admin_app.extensions["services"].mail_dispatch_service
        assert dispatcher.resolve_system_template(db, event_type=path).subject == default_subject
        assert db.query(PlatformMailTemplate).count() == 0
    # Druga osoba ma starszą wersję: konflikt zamiast nadpisania.
    stale = editor(path + "/draft", base_revision="0", subject="Cudza", html_body="<p>x</p>", text_body="x")
    assert stale.status_code == 409 and stale.json["draft"]["subject"] == "Nowy {{ submission_id }}"
    revision = response.json["draft"]["revision"]
    assert editor(path + "/activate", base_revision=str(revision + 5)).status_code == 409
    activated = editor(path + "/activate", base_revision=str(revision), note="Pierwsza zmiana")
    assert activated.status_code == 200 and activated.json["version"]["status"] == "active"
    with factory(admin_app)() as db:
        live = db.query(PlatformMailTemplate).filter_by(template_type=path).one()
        assert (live.subject, live.is_active) == ("Nowy {{ submission_id }}", True)
        assert db.query(PlatformMailTemplateVersion).filter_by(template_type=path, status="active").count() == 1
    # Kolejna aktywacja archiwizuje poprzednią wersję; zawsze jedna aktywna.
    second = editor(path + "/draft", base_revision="0", subject="Druga", html_body="<p>Druga</p>", text_body="Druga")
    editor(path + "/activate", base_revision=str(second.json["draft"]["revision"]))
    with factory(admin_app)() as db:
        statuses = sorted(version.status for version in db.query(PlatformMailTemplateVersion).filter_by(template_type=path))
        assert statuses == ["active", "archived"]


def test_activation_refuses_invalid_draft_and_keeps_sent_content(admin_app, editor):
    path = "form_draft_resume"
    draft = editor(path + "/draft", base_revision="0", subject="Link", html_body="<p>Bez linku</p>", text_body="Bez linku")
    result = editor(path + "/activate", base_revision=str(draft.json["draft"]["revision"]))
    assert result.status_code == 422 and any(item["code"] == "required_link" for item in result.json["validation"]["issues"])
    with factory(admin_app)() as db:
        assert db.query(PlatformMailTemplate).count() == 0


def test_restore_previous_version_creates_draft_and_history_is_never_lost(admin_app, admin_client, editor):  # noqa: F811
    path = "stage_rollback"
    editor(path, action="save", subject="Pierwsza", html_body="<p>Pierwsza</p>", text_body="Pierwsza")
    editor(path, action="save", subject="Druga", html_body="<p>Druga</p>", text_body="Druga")
    history = admin_client.get(BASE + path + "/versions").json["versions"]
    first = next(item for item in history if item["subject"] == "Pierwsza")
    detail = admin_client.get(BASE + path + f"/versions/{first['id']}").json
    assert ["removed", "Druga"] in detail["diff"]["subject"] and ["added", "Pierwsza"] in detail["diff"]["subject"]
    assert "Pierwsza" in detail["preview_html"]
    restored = editor(path + "/draft", base_revision="0", source="restore", subject=first["subject"], html_body="<p>Pierwsza</p>", text_body="Pierwsza")
    assert restored.json["draft"]["status"] == "draft"
    with factory(admin_app)() as db:
        assert db.query(PlatformMailTemplate).filter_by(template_type=path).one().subject == "Druga"
    # Powrót do plików zachowuje własną treść w historii.
    assert editor(path, action="restore").status_code == 302
    with factory(admin_app)() as db:
        assert db.query(PlatformMailTemplate).filter_by(template_type=path).count() == 0
        assert {version.subject for version in db.query(PlatformMailTemplateVersion).filter_by(template_type=path)} >= {"Pierwsza", "Druga"}
    discard = editor(path + "/discard", base_revision=str(restored.json["draft"]["revision"]))
    assert discard.status_code == 200 and discard.json["content"]["subject"] == load_default_template(path).subject


def test_legacy_override_is_archived_on_first_activation(admin_app):
    service = PlatformMailVersionService()
    with factory(admin_app)() as db:
        db.add(PlatformMailTemplate(template_type="document_received", name="Stary", subject="Stary temat", html_body="<p>Stary</p>", text_body="Stary", is_active=True))
        db.commit()
        draft = service.save_draft(db, "document_received", subject="Nowy", html_body="<p>Nowy</p>", text_body="Nowy", user_id=None, base_revision=0)
        service.activate(db, "document_received", base_revision=draft.revision, user_id=None)
        db.commit()
        archived = db.query(PlatformMailTemplateVersion).filter_by(status="archived").one()
        assert (archived.source, archived.subject, archived.number) == ("legacy", "Stary temat", 1)
        assert db.query(PlatformMailTemplateVersion).filter_by(status="active").one().number == 2
        with pytest.raises(VersionConflict):
            service.discard_draft(db, "document_received", base_revision=1)
    assert ["added", "Nowy"] in diff_tokens("Stary", "Nowy")


def test_version_of_another_message_is_not_served(admin_app, admin_client, editor):  # noqa: F811
    editor("stage_rollback", action="save", subject="Cofnięcie", html_body="<p>Cofnięcie</p>", text_body="Cofnięcie")
    with factory(admin_app)() as db:
        version_id = db.query(PlatformMailTemplateVersion).one().id
    assert admin_client.get(BASE + f"stage_rollback/versions/{version_id}").status_code == 200
    assert admin_client.get(BASE + f"document_received/versions/{version_id}").status_code == 404


# ---------- podgląd ----------

def test_preview_renders_unsaved_content_with_synthetic_data_and_has_no_side_effects(admin_app, editor):
    before = counts(admin_app)
    response = editor("training_survey_invitation/preview", subject="Ankieta {{ survey_name }}",
                      html_body="<p>Dzień dobry {{ imie }}</p>{% if survey_description %}<p>Opis: {{ survey_description }}</p>{% endif %}",
                      text_body="Dzień dobry {{ imie }}", sample_values=json.dumps({"imie": "<script>alert(1)</script>", "mail_action_url": "https://real.test"}))
    payload = response.json
    assert response.status_code == 200 and payload["subject"] == "Ankieta Ankieta po szkoleniu"
    assert "&lt;script&gt;" in payload["html"] and "<script>alert" not in payload["html"]
    assert "real.test" not in payload["html"] and "example.invalid" in payload["source_html"]
    assert 'sandbox' not in payload["html"] and "Content-Security-Policy" in payload["html"]
    assert "Dzień dobry" in payload["text"]
    minimal = editor("training_survey_invitation/preview", scenario="minimal", subject="A", text_body="t",
                     html_body="{% if pdf_filename %}<p>Opis widoczny</p>{% endif %}<p>x</p>").json
    assert "Opis widoczny" not in minimal["html"]
    long = editor("submission_received/preview", scenario="long", subject="{{ form_name }}", html_body="<p>{{ nazwisko }}</p>", text_body="t").json
    assert "Konstantynopolitańczykiewicz" in long["html"]
    broken = editor("submission_received/preview", subject="T", html_body="<p>{% if %}</p>", text_body="t")
    assert broken.status_code == 422 and broken.json["validation"]["errors"]
    assert counts(admin_app) == before


# ---------- import i eksport ----------

def test_import_analyses_files_without_saving(admin_app, admin_client, editor):  # noqa: F811
    before = counts(admin_app)
    upload = lambda name, data: admin_client.post(BASE + "submission_received/import",  # noqa: E731
                                                 data={"csrf_token": editor.token, "file": (io.BytesIO(data), name)},
                                                 content_type="multipart/form-data")
    html = upload("mail.html", b"<html><body><p>Witaj {{ imie }}</p><script>alert(1)</script><img src='https://x.test/a.png'></body></html>").json
    assert html["content"]["html_body"] == "<p>Witaj {{ imie }}</p>" and html["content"]["text_body"]
    assert any("skrypty" in item for item in html["warnings"]) and any("Zewnętrzne" in item for item in html["warnings"])
    exported = admin_client.get(BASE + "agreement_signed_by_office/export?format=json")
    document = json.loads(exported.data)
    assert document["format"] == "platform-mail-template" and document["version"] == 1
    assert not {"smtp", "smtp_config", "password", "recipient", "token"} & set(document)
    other = upload("w.json", exported.data).json
    assert other["content"]["subject"] == document["subject"] and "innej wiadomości" in other["warnings"][0]
    assert upload("w.json", b'{"format": "inny"}').status_code == 422
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as handle:
        for index in range(60):
            handle.writestr(f"plik{index}.txt", "x")
    assert "zbyt wiele" in upload("duzo.zip", archive.getvalue()).json["error"]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as handle:
        handle.writestr("email.html", "<p>" + "a" * (6 * 1024 * 1024) + "</p>")
    assert "zbyt duże" in upload("bomba.zip", archive.getvalue()).json["error"]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("../evil.html", "<p>x</p>")
    assert upload("slip.zip", archive.getvalue()).status_code == 422
    assert upload("plik.exe", b"MZ").status_code == 422
    assert counts(admin_app) == before


def test_export_formats(admin_client, editor):  # noqa: F811
    html = admin_client.get(BASE + "form_draft_resume/export?format=html")
    assert html.mimetype == "text/html" and b"draft_resume_url" in html.data
    assert admin_client.get(BASE + "form_draft_resume/export?format=txt").mimetype == "text/plain"
    archive = zipfile.ZipFile(io.BytesIO(admin_client.get(BASE + "form_draft_resume/export?format=zip").data))
    assert sorted(archive.namelist()) == ["email.html", "email.txt", "template.json"]
    assert import_mail_template_zip(admin_client.get(BASE + "form_draft_resume/export?format=zip").data).body_html


# ---------- wysyłka testowa ----------

def test_test_send_is_marked_limited_and_never_touches_submissions(admin_app, editor):
    sent = []
    services = admin_app.extensions["services"]
    services.mail_dispatch_service.smtp_sender = lambda **kwargs: sent.append(kwargs)
    with factory(admin_app)() as db:
        services.mail_settings_service.get_or_create_system_settings(db).smtp_config = {"host": "smtp.example.test", "mail_from": "a@example.test"}
        db.commit()
    content = {"subject": "Link {{ form_title }}", "html_body": '<p><a href="{{ draft_resume_url }}">Dokończ</a></p>', "text_body": "Link"}
    assert editor("form_draft_resume/test-send", recipient="obcy@example.test", **content).status_code == 422
    result = editor("form_draft_resume/test-send", recipient="admin@example.com", **content)
    assert result.status_code == 200 and sent[0]["subject"].startswith("[TEST] Link")
    assert sent[0]["to_emails"] == ["admin@example.com"] and "example.invalid" in sent[0]["html_body"]
    assert "WIADOMOŚĆ TESTOWA" in sent[0]["text_body"]
    with factory(admin_app)() as db:
        logs = db.query(EmailLog).all()
        assert [(log.event_type, log.public_submission_id) for log in logs] == [("smtp_test", "")]
        assert db.query(FormSubmission).count() == 0
    statuses = [editor("form_draft_resume/test-send", recipient="admin@example.com", **content).status_code for _ in range(3)]
    assert statuses[-1] == 429

    def broken(**kwargs):
        raise RuntimeError("535 Authentication failed for user secret-login password=hunter2")
    services.mail_dispatch_service.smtp_sender = broken
    services.admin_login_rate_limit_service.consume_request = lambda *args, **kwargs: True
    failure = editor("form_draft_resume/test-send", recipient="admin@example.com", **content)
    assert failure.status_code == 502 and "hunter2" not in failure.get_data(as_text=True)


# ---------- dostęp ----------

def test_access_csrf_and_duplicate(admin_app, admin_client, editor):  # noqa: F811
    form_id = create_form(admin_app, slug="kopia_form", name="Kopia")
    response = editor("returned_for_correction/duplicate", form_id=str(form_id))
    assert response.status_code == 302
    with factory(admin_app)() as db:
        copy = db.query(MailTemplate).filter_by(form_id=form_id).one()
        assert (copy.is_active, copy.template_type) == (False, "returned_for_correction")
    assert editor("submission_received/duplicate", form_id=str(form_id)).status_code == 400
    assert admin_client.post(BASE + "stage_rollback/draft", data={"subject": "x"}).status_code == 400
    admin_client.post("/admin/logout", data={"csrf_token": editor.token})
    create_user(admin_app, email="zwykly@example.com", role="admin")
    login(admin_client, email="zwykly@example.com")
    token = admin_csrf(admin_client)
    assert admin_client.get("/admin/mail-settings/system-templates").status_code == 403
    for path in ("stage_rollback/draft", "stage_rollback/activate", "stage_rollback/preview", "stage_rollback/test-send",
                 "stage_rollback/import", "stage_rollback/remove-override", "stage_rollback/duplicate"):
        assert admin_client.post(BASE + path, data={"csrf_token": token}).status_code == 403, path
    assert admin_client.get(BASE + "stage_rollback/export").status_code == 403
    assert admin_client.get(BASE + "nieznany").status_code in {403, 404}


# ---------- migracja ----------

def test_versions_migration_is_additive_and_reversible(monkeypatch):
    migration = importlib.import_module("migrations.versions.20261221_0054_platform_mail_template_versions")
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    Table("users", metadata, Column("id", Integer, primary_key=True))
    live = Table("platform_mail_templates", metadata, Column("id", Integer, primary_key=True), Column("subject", Integer))
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(live.insert().values(id=3, subject=1))
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        assert "platform_mail_template_versions" in inspect(connection).get_table_names()
        assert connection.execute(live.select()).mappings().one()["id"] == 3
        migration.downgrade()
        assert "platform_mail_template_versions" not in inspect(connection).get_table_names()
        assert connection.execute(live.select()).mappings().one()["id"] == 3
    for dialect in (postgresql.dialect(), mysql.dialect()):
        ddl = str(CreateTable(PlatformMailTemplateVersion.__table__).compile(dialect=dialect)).upper()
        assert "PLATFORM_MAIL_TEMPLATE_VERSIONS" in ddl and "UQ_PLATFORM_MAIL_TEMPLATE_VERSIONS_NUMBER" in ddl


def test_workflow_dispatch_still_uses_live_template_only(admin_app, editor):
    """Dispatch after draft and after activation: draft never sent, activated content sent."""
    form_id = create_form(admin_app, slug="workflow_mail", name="Workflow")
    services = admin_app.extensions["services"]
    sent = []
    services.mail_dispatch_service.smtp_sender = lambda **kwargs: sent.append(kwargs)
    draft = editor("auto_rejected_by_condition/draft", base_revision="0", subject="Robocza {{ submission_id }}",
                   html_body="<p>{{ qualification_message }}</p>", text_body="x")
    with factory(admin_app)() as db:
        form = db.get(Form, form_id)
        submission = FormSubmission(submission_id="WF-1", form_slug=form.slug, form_name=form.name, email="jan@example.com")
        db.add(submission)
        db.commit()
        with admin_app.test_request_context("/"):
            services.mail_dispatch_service.dispatch_formatted_notice(db=db, form=form, submission=submission, event_type="auto_rejected_by_condition",
                                                                     recipient=submission.email, template_context={"qualification_message": "Brak"})
    assert not sent[0]["subject"].startswith("Robocza")
    editor("auto_rejected_by_condition/activate", base_revision=str(draft.json["draft"]["revision"]))
    with factory(admin_app)() as db:
        form = db.get(Form, form_id)
        submission = db.query(FormSubmission).filter_by(submission_id="WF-1").one()
        with admin_app.test_request_context("/"):
            services.mail_dispatch_service.dispatch_formatted_notice(db=db, form=form, submission=submission, event_type="auto_rejected_by_condition",
                                                                     recipient=submission.email, template_context={"qualification_message": "Brak"})
    assert sent[1]["subject"] == "Robocza WF-1"


def test_summary_counts():
    result = summary(validate_template("submission_received", subject="", html_body="", text_body=""))
    assert result["ok"] is False and result["errors"] == 3
    with pytest.raises(MailImportError):
        import_mail_template_zip(b"not a zip")
