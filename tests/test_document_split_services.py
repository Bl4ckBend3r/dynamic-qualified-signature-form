import logging
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest
from flask import Flask
from test_signature_verifier import signed_pdf_factory

from services.document_service import DocumentService, build_signed_filename
from services import declaration_service
from services.documents import document_generation_service
from services.documents.document_access_service import DocumentAccessService
from services.documents.agreement_flow_service import AgreementFlowService
from services.documents.declaration_flow_service import DeclarationFlowService
from services.documents.document_download_service import DocumentDownloadService
from services.documents.document_signing_service import DocumentSigningService
from services.documents.document_storage_service import DocumentStorageError, DocumentStorageService
from services.documents.document_view_service import DocumentViewService
from services.documents.pdf_render_service import PdfRenderError, PdfRenderService
from services.documents.signed_document_service import SignedDocumentError, SignedDocumentService
from services.document_naming_service import build_uploaded_document_filename, uploaded_filename_with_suffix
from services.nextcloud_storage import NextcloudStorage
from services.submission_document_service import SubmissionDocumentService
from services.submission_service import SubmissionService
from testing_support import InMemoryStorage


class DummyStorage:
    def __init__(self):
        self.direct = {"output/sample/deklaracje/plik.pdf": b"%PDF from metadata"}
        self.legacy = {("sample", "plik.pdf"): b"%PDF legacy"}
        self.read_paths = []
        self.legacy_calls = []
        self.saved = []
        self.updated = []

    def read_bytes(self, path):
        self.read_paths.append(path)
        return self.direct[path]

    def get_pdf_bytes(self, slug, filename):
        self.legacy_calls.append((slug, filename))
        return self.legacy[(slug, filename)]

    def save_pdf(self, slug, filename, document_bytes, **kwargs):
        self.saved.append((slug, filename, document_bytes, kwargs))

    def update_csv_row_by_submission_id(self, slug, submission_id, updates):
        self.updated.append((slug, submission_id, updates))
        return True


class TransactionalPdfStorage:
    def __init__(self, initial=None):
        self.files = dict(initial or {})

    def pdf_storage_path(self, slug, filename, document_type=None, signed=None):
        return f"output/{slug}/pdf/{filename}"

    def ensure_form_output_structure(self, _slug):
        return None

    def exists(self, path):
        return path in self.files

    def read_bytes(self, path):
        return self.files[path]

    def write_bytes(self, path, content, content_type=None):
        self.files[path] = bytes(content)

    def delete(self, path, missing_ok=False):
        if path in self.files:
            del self.files[path]
        elif not missing_ok:
            raise FileNotFoundError(path)

    def save_pdf(self, slug, filename, document_bytes, **kwargs):
        self.files[self.pdf_storage_path(slug, filename, **kwargs)] = bytes(document_bytes)


@pytest.mark.parametrize("document_id,trainings,expected", [
    ("declaration", ["Łódź — podstawy", "Kraków + analiza"], "Żaneta_Łuczak-deklaracja-Łódź — podstawy+Kraków + analiza.pdf"),
    ("agreement", "Prawo i podatki", "Żaneta_Łuczak-umowa-Prawo i podatki.pdf"),
    ("training_agreement", "Prawo i podatki", "Żaneta_Łuczak-umowa-Prawo i podatki.pdf"),
    ("declaration", [], "Żaneta_Łuczak-deklaracja-Bez szkolenia.pdf"),
])
def test_participant_uploaded_filename(document_id, trainings, expected):
    row = {"first_name": "Żaneta", "last_name": "Łuczak"}
    assert build_uploaded_document_filename(row, document_id, trainings) == expected


def test_participant_uploaded_filename_sanitizes_and_limits_bytes():
    row = {"imiona": "A/da", "nazwisko": "Nowa:*"}
    name = build_uploaded_document_filename(row, "declaration", "Zaświadczenie? <>\\/" + "ó" * 200)
    assert name.startswith("A_da_Nowa-deklaracja-Zaświadczenie_")
    assert len(name.encode("utf-8")) <= 184
    assert len(uploaded_filename_with_suffix(name, 10000).encode("utf-8")) <= 184
    assert all(character not in name for character in '<>:"/\\|?*')
    assert build_uploaded_document_filename(
        {"imiona": "Zo\u0301fia", "nazwisko": "No\u0301wak"},
        "agreement", "Ło\u0301dź",
    ) == "Zófia_Nówak-umowa-Łódź.pdf"


def test_unique_participant_pdf_write_collisions_concurrency_and_rollback():
    storage = InMemoryStorage({})
    service = DocumentStorageService()
    name = "Żaneta_Łuczak-deklaracja-Łódź.pdf"
    barrier = Barrier(8)

    def write(index):
        barrier.wait()
        return service.save_pdf_recoverable(
            storage=storage, slug="one", filename=name, document_bytes=str(index).encode(),
            document_type="declaration", signed=True, unique=True,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = list(pool.map(write, range(8)))
    assert {receipt.filename for receipt in receipts} == {
        name, *(f"Żaneta_Łuczak-deklaracja-Łódź-{number}.pdf" for number in range(2, 9))
    }
    assert {storage.read_bytes(receipt.storage_path) for receipt in receipts} == {
        str(number).encode() for number in range(8)
    }
    other = service.save_pdf_recoverable(
        storage=storage, slug="other", filename=name, document_bytes=b"other",
        document_type="declaration", signed=True, unique=True,
    )
    assert other.filename == name
    service.rollback_pdf_write(storage=storage, receipt=receipts[0])
    assert not storage.exists(receipts[0].storage_path)
    assert all(storage.exists(receipt.storage_path) for receipt in receipts[1:])
    assert storage.read_bytes(other.storage_path) == b"other"


def test_nextcloud_unique_write_uses_conditional_put(monkeypatch):
    storage = NextcloudStorage("https://cloud.test", "user", "secret")
    calls = []
    statuses = iter((201, 412))
    def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return SimpleNamespace(status_code=next(statuses))
    monkeypatch.setattr(storage, "_request", request)
    assert storage.write_bytes_if_absent("output/x.pdf", b"one", "application/pdf")
    assert not storage.write_bytes_if_absent("output/x.pdf", b"two", "application/pdf")
    assert all(call[2]["headers"]["If-None-Match"] == "*" for call in calls)


def test_unique_local_pdf_write_uses_exclusive_creation(tmp_path):
    class LocalStorage:
        def pdf_storage_path(self, _slug, filename, **_kwargs):
            return str(tmp_path / filename)

    storage = LocalStorage()
    service = DocumentStorageService()
    first = service.save_pdf_recoverable(
        storage=storage, slug="form", filename="Anna_Nowak-umowa-Test.pdf",
        document_bytes=b"first", document_type="agreement", signed=True, unique=True,
    )
    second = service.save_pdf_recoverable(
        storage=storage, slug="form", filename="Anna_Nowak-umowa-Test.pdf",
        document_bytes=b"second", document_type="agreement", signed=True, unique=True,
    )
    assert first.filename == "Anna_Nowak-umowa-Test.pdf"
    assert second.filename == "Anna_Nowak-umowa-Test-2.pdf"
    assert (tmp_path / first.filename).read_bytes() == b"first"
    assert (tmp_path / second.filename).read_bytes() == b"second"
    service.rollback_pdf_write(storage=storage, receipt=second)
    assert not (tmp_path / second.filename).exists()
    assert (tmp_path / first.filename).read_bytes() == b"first"


def test_legacy_participant_document_upload_uses_allocated_name_and_rolls_back(monkeypatch):
    storage = InMemoryStorage({})
    service = DocumentService(
        storage=storage, submission_repository=SimpleNamespace(supports_file_metadata=True),
    )
    row = {"submission_id": "public", "form_slug": "form", "imiona": "Żaneta",
           "nazwisko": "Łuczak", "selected_trainings": [{"id": "a", "name": "Łódź"}]}
    monkeypatch.setattr(service, "_require_version_completion", lambda *_args: None)
    monkeypatch.setattr(service, "require_workflow_document_action", lambda *_args: None)
    monkeypatch.setattr(service, "_row", lambda *_args: row)
    monkeypatch.setattr(service, "_slug", lambda *_args: "form")
    monkeypatch.setattr(service, "_submission_id", lambda *_args: "public")
    monkeypatch.setattr(service, "_signed_document_target", lambda *_args: ("generated.pdf", "generated-signed.pdf", None))
    service.workflow_service = SimpleNamespace(definition_for=lambda *_args: {})
    monkeypatch.setattr(service, "get_document_by_id", lambda *_args: {})
    monkeypatch.setattr(service, "compare_signed_revision", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("source comparison must not run")))
    monkeypatch.setattr(service, "_log_document_write", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(service, "_signed_updates", lambda *_args: {})
    monkeypatch.setattr(service, "_update_submission", lambda *_args: None)
    monkeypatch.setattr(service, "_audit", lambda *_args, **_kwargs: None)
    recorded = []
    monkeypatch.setattr(service.submission_document_service, "record_signed_document",
                        lambda **kwargs: recorded.append(kwargs) or True)
    app = Flask(__name__)
    app.extensions["services"] = SimpleNamespace(document_signing_service=SimpleNamespace(
        verify_uploaded_pdf=lambda *_args, **_kwargs: {"is_signed": True, "result": "SIGNATURE_PRESENT"},
    ))
    app.config["TEMP_DIR"] = "tmp"
    app.config["DATABASE_URL"] = ""
    app.config["DOCUMENT_SOURCE_MATCH_REQUIRED"] = False
    upload = SimpleNamespace(filename="original.pdf", mimetype="application/pdf",
                             read=lambda: b"%PDF-1.4\nsigned")
    with app.app_context():
        first = service.upload_signed_document(row, "agreement", upload)
        second = service.upload_signed_document(row, "agreement", upload)
        assert first["signed_filename"] == "Żaneta_Łuczak-umowa-Łódź.pdf"
        assert second["signed_filename"] == "Żaneta_Łuczak-umowa-Łódź-2.pdf"
        assert [item["original_filename"] for item in recorded] == ["original.pdf"] * 2
        assert all(storage.read_bytes(item["storage_path"]) == b"%PDF-1.4\nsigned" for item in recorded)
        monkeypatch.setattr(service.submission_document_service, "record_signed_document", lambda **_kwargs: False)
        with pytest.raises(RuntimeError, match="metadanych"):
            service.upload_signed_document(row, "agreement", upload)
        third_path = recorded[0]["storage_path"].replace("Łódź.pdf", "Łódź-3.pdf")
        assert not storage.exists(third_path)
        assert all(storage.exists(item["storage_path"]) for item in recorded)


class FakePdfRenderer:
    def __init__(self):
        self.calls = []

    def render_document_pdf_bytes(self, **kwargs):
        self.calls.append(kwargs)
        return b"%PDF-1.4\nrendered\n"


class FakeDocumentStorageService:
    def __init__(self):
        self.saved = []

    def save_pdf(self, **kwargs):
        self.saved.append(kwargs)


class DummyRepository:
    def __init__(self, metadata):
        self.metadata = metadata
        self.updated = []
        self.recorded = []

    def get_file_metadata(self, submission_id, filename, *, signed):
        return self.metadata

    def update(self, submission_id, updates):
        self.updated.append((submission_id, updates))
        return True

    def record_file(self, submission_id, metadata):
        self.recorded.append((submission_id, metadata))
        return True

    def list_submission_files(self, submission_id):
        return [self.metadata] if self.metadata else []


class FakeDocumentService:
    def __init__(self):
        self.read_calls = []
        self.generated_collections = []
        self.generated_documents = []

    def verify_download_token(self, submission, token):
        return token == submission.get("access_token")

    def read_document_bytes_for_download(self, submission, filename, *, signed):
        self.read_calls.append((submission["submission_id"], filename, signed))
        return b"%PDF delegated"

    def get_document_by_id(self, form_config, document_id):
        return {
            "id": document_id,
            "repeat_over": "selected_trainings",
            "repeat_item_alias": "training",
            "template_html": "<main class=\"document\">Umowa</main>",
        }

    def generate_documents_for_collection(self, *args, **kwargs):
        self.generated_collections.append((args, kwargs))
        return [{"filename": "umowa.pdf"}]

    def generate_document(self, *args, **kwargs):
        self.generated_documents.append((args, kwargs))
        return {"filename": "deklaracja.pdf", "created": True}


def test_document_service_prefers_submission_file_storage_path():
    storage = DummyStorage()
    service = DocumentService(
        storage=storage,
        submission_repository=DummyRepository({"storage_path": "output/sample/deklaracje/plik.pdf"}),
    )

    payload = service.read_document_bytes_for_download(
        {"submission_id": "abc", "form_slug": "sample"},
        "plik.pdf",
        signed=False,
    )

    assert payload == b"%PDF from metadata"
    assert storage.read_paths == ["output/sample/deklaracje/plik.pdf"]
    assert storage.legacy_calls == []


def test_document_storage_strict_mode_blocks_legacy_lookup():
    storage = DummyStorage()
    service = DocumentStorageService()

    with pytest.raises(DocumentStorageError):
        service.read_document_bytes(
            storage=storage,
            slug="sample",
            filename="plik.pdf",
            metadata=None,
            submission_id="abc",
            strict_metadata=True,
        )

    assert storage.legacy_calls == []


def test_document_storage_strict_logging_has_no_sensitive_form_data(caplog):
    storage = DummyStorage()
    service = DocumentStorageService()

    with caplog.at_level(logging.ERROR), pytest.raises(DocumentStorageError):
        service.read_document_bytes(
            storage=storage,
            slug="sample",
            filename="plik.pdf",
            metadata=None,
            submission_id="abc",
            strict_metadata=True,
        )

    assert "strict_document_metadata_missing" in caplog.text
    assert "submission_id=abc" in caplog.text
    assert "90010112346" not in caplog.text
    assert "Jan Kowalski" not in caplog.text


def test_document_storage_rollback_to_legacy_when_strict_disabled():
    storage = DummyStorage()
    service = DocumentStorageService()

    payload = service.read_document_bytes(
        storage=storage,
        slug="sample",
        filename="plik.pdf",
        metadata=None,
        submission_id="abc",
        strict_metadata=False,
    )

    assert payload == b"%PDF legacy"
    assert storage.legacy_calls == [("sample", "plik.pdf")]


@pytest.mark.parametrize("metadata", [
    {"storage_path": "output/sample/deklaracje/plik.pdf"},
    {"storage_path": ""},
])
def test_document_storage_does_not_fallback_to_another_pdf_when_metadata_path_fails(metadata):
    storage = DummyStorage()
    storage.direct.clear()
    storage.legacy[("sample", "plik.pdf")] = b"%PDF from another submission"

    with pytest.raises(DocumentStorageError):
        DocumentStorageService().read_document_bytes(
            storage=storage,
            slug="sample",
            filename="plik.pdf",
            metadata=metadata,
            submission_id="abc",
            strict_metadata=False,
        )

    assert storage.read_paths == (["output/sample/deklaracje/plik.pdf"] if metadata["storage_path"] else [])
    assert storage.legacy_calls == []


def test_document_view_prefers_submission_file_metadata():
    service = DocumentViewService()

    view = service.build_documents_view(
        row={"process_status": "FORM_SUBMITTED", "declaration_filename": "legacy.pdf"},
        documents_config=[{"id": "declaration", "label": "Deklaracja"}],
        download_url_builder=lambda filename, signed=False: f"/d/{filename}",
        document_files=[
            {
                "document_type": "declaration",
                "filename": "z-metadanych.pdf",
                "signed": False,
                "signature_status": "",
                "generated_at": "2026-06-10",
            }
        ],
    )

    assert view["documents"][0]["filename"] == "z-metadanych.pdf"
    assert view["documents"][0]["source"] == "submission_file"
    assert view["documents"][0]["used_legacy_fallback"] is False


def test_document_view_legacy_fallback_is_marked_and_logged(caplog):
    service = DocumentViewService()

    with caplog.at_level(logging.WARNING):
        view = service.build_documents_view(
            row={"process_status": "FORM_SUBMITTED", "declaration_filename": "legacy.pdf"},
            documents_config=[{"id": "declaration", "label": "Deklaracja"}],
            download_url_builder=lambda filename, signed=False: f"/d/{filename}",
            document_files=[],
        )

    assert view["documents"][0]["filename"] == "legacy.pdf"
    assert view["documents"][0]["source"] == "legacy"
    assert view["documents"][0]["used_legacy_fallback"] is True
    assert "Legacy document view fallback" in caplog.text


def test_document_download_service_validates_access_and_reads_bytes():
    service = DocumentDownloadService(access_service=DocumentAccessService())
    document_service = FakeDocumentService()
    submission = {"submission_id": "abc", "form_slug": "sample", "access_token": "secret"}

    assert service.verify_access(
        document_service=document_service,
        submission=submission,
        token="secret",
    )
    download = service.prepare_download(
        document_service=document_service,
        submission=submission,
        filename="plik.pdf",
        signed=True,
    )

    assert download.pdf_bytes == b"%PDF delegated"
    assert download.download_name == "plik.pdf"
    assert document_service.read_calls == [("abc", "plik.pdf", True)]


def test_document_signing_service_saves_signed_submission_pdf(tmp_path):
    storage = DummyStorage()
    repository = DummyRepository(metadata=None)
    signing_service = DocumentSigningService(
        storage=storage,
        submission_repository=repository,
        submission_service=SimpleNamespace(
            build_signed_pdf_filename=lambda slug, submission_id: f"{slug}-{submission_id}-signed.pdf"
        ),
        verifier=lambda path: {
            "is_signed": True,
            "is_szafir_signature": True,
            "signature_type": "mszafir",
            "cryptographically_valid": True,
            "integrity_ok": True,
            "trusted": True,
            "validation_status": "PRESENT",
            "signatures": [{"integrity_ok": True, "cryptographically_valid": True,
                            "trusted": True, "revoked": False, "docmdp_ok": True}],
        },
    )
    uploaded_file = SimpleNamespace(
        filename="signed.pdf",
        mimetype="application/pdf",
        read=lambda: b"%PDF-1.4\nsigned",
    )

    result = signing_service.upload_signed_submission_pdf(
        slug="sample",
        submission_id="abc",
        uploaded_file=uploaded_file,
        temp_dir=tmp_path,
    )

    assert result.signed_filename == "sample-abc-signed.pdf"
    assert storage.saved[0][0:3] == ("sample", "sample-abc-signed.pdf", b"%PDF-1.4\nsigned")
    assert storage.saved[0][3]["signed"] is True
    assert repository.updated == [("abc", {"signed_pdf_filename": "sample-abc-signed.pdf"})]
    assert repository.recorded[0][1]["filename"] == "sample-abc-signed.pdf"
    assert repository.recorded[0][1]["signed"] is True

def test_document_signing_service_accepts_trusted_profile_submission_pdf(tmp_path):
    storage = DummyStorage()
    repository = DummyRepository(metadata=None)
    signing_service = DocumentSigningService(
        storage=storage,
        submission_repository=repository,
        submission_service=SimpleNamespace(
            build_signed_pdf_filename=lambda slug, submission_id: f"{slug}-{submission_id}-signed.pdf"
        ),
        verifier=lambda path: {
            "is_signed": True,
            "is_trusted_profile_signature": True,
            "signature_type": "profil_zaufany",
            "cryptographically_valid": True,
            "integrity_ok": True,
            "trusted": True,
            "validation_status": "PRESENT",
            "signatures": [{"integrity_ok": True, "cryptographically_valid": True,
                            "trusted": True, "revoked": False, "docmdp_ok": True}],
        },
    )
    uploaded_file = SimpleNamespace(
        filename="profil-zaufany.pdf",
        mimetype="application/pdf",
        read=lambda: b"%PDF-1.4\nsigned",
    )

    result = signing_service.upload_signed_submission_pdf(
        slug="sample",
        submission_id="abc",
        uploaded_file=uploaded_file,
        temp_dir=tmp_path,
    )

    assert result.signed_filename == "sample-abc-signed.pdf"
    assert repository.updated == [
        ("abc", {"signed_pdf_filename": "sample-abc-signed.pdf"})
    ]


@pytest.mark.parametrize('provider', ['personal', 'other'])
def test_submission_pdf_accepts_real_verified_signature_from_any_provider(
    signed_pdf_factory, tmp_path, provider
):
    from io import BytesIO
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    output = BytesIO()
    writer.write(output)
    signed = signed_pdf_factory(output.getvalue(), provider)
    storage = DummyStorage()
    repository = DummyRepository(metadata=None)
    signing_service = DocumentSigningService(
        storage=storage,
        submission_repository=repository,
        submission_service=SimpleNamespace(
            build_signed_pdf_filename=lambda slug, submission_id: f'{slug}-{submission_id}-signed.pdf'),
    )
    uploaded_file = SimpleNamespace(
        filename='signed.pdf', mimetype='application/pdf', read=lambda: signed)

    result = signing_service.upload_signed_submission_pdf(
        slug='any-form', submission_id='abc', uploaded_file=uploaded_file, temp_dir=tmp_path)

    assert result.verification['result'] == 'SIGNATURE_PRESENT'
    assert result.signed_filename == 'any-form-abc-signed.pdf'

def test_transactional_pdf_write_deletes_new_file_when_later_step_fails():
    storage = TransactionalPdfStorage()
    service = DocumentStorageService()

    with pytest.raises(RuntimeError, match="metadata"):
        with service.transactional_pdf_write(
            storage=storage,
            slug="sample",
            filename="document.pdf",
            document_bytes=b"new",
            document_type=None,
            signed=False,
        ):
            raise RuntimeError("metadata failed")

    assert storage.files == {}


def test_transactional_pdf_write_restores_previous_file_when_later_step_fails():
    path = "output/sample/pdf/document.pdf"
    storage = TransactionalPdfStorage({path: b"previous"})
    service = DocumentStorageService()

    with pytest.raises(RuntimeError, match="metadata"):
        with service.transactional_pdf_write(
            storage=storage,
            slug="sample",
            filename="document.pdf",
            document_bytes=b"replacement",
            document_type=None,
            signed=False,
        ):
            raise RuntimeError("metadata failed")

    assert storage.files[path] == b"previous"


def test_document_signing_service_rolls_back_pdf_and_does_not_update_submission_when_metadata_fails(tmp_path):
    storage = TransactionalPdfStorage()
    repository = DummyRepository(metadata=None)
    repository.supports_file_metadata = True
    repository.record_file = lambda *_args, **_kwargs: False
    signing_service = DocumentSigningService(
        storage=storage,
        submission_repository=repository,
        submission_service=SimpleNamespace(build_signed_pdf_filename=lambda *_args: "signed.pdf"),
        verifier=lambda _path: {
            "is_signed": True,
            "signature_type": "mszafir",
            "cryptographically_valid": True,
            "integrity_ok": True,
            "trusted": True,
            "validation_status": "PRESENT",
            "signatures": [{"integrity_ok": True, "cryptographically_valid": True,
                            "trusted": True, "revoked": False, "docmdp_ok": True}],
        },
    )
    uploaded_file = SimpleNamespace(
        filename="signed.pdf",
        mimetype="application/pdf",
        read=lambda: b"%PDF-1.4\nsigned",
    )

    with pytest.raises(RuntimeError, match="metadanych"):
        signing_service.upload_signed_submission_pdf(
            slug="sample", submission_id="abc", uploaded_file=uploaded_file, temp_dir=tmp_path
        )

    assert storage.files == {}
    assert repository.updated == []


def test_submission_service_requires_pdf_metadata_for_database_repository(monkeypatch):
    storage = TransactionalPdfStorage()
    repository = DummyRepository(metadata=None)
    repository.supports_file_metadata = True
    metadata_service = SimpleNamespace(record_generated_document=lambda **_kwargs: False)
    service = SubmissionService(
        repository,
        storage=storage,
        document_service=SimpleNamespace(document_storage_service=DocumentStorageService()),
        submission_document_service=metadata_service,
    )
    monkeypatch.setattr(service, "_render_form_pdf_bytes", lambda *_args, **_kwargs: b"%PDF-1.4\nform")

    with pytest.raises(RuntimeError, match="metadanych"):
        service._generate_form_pdf(
            form_slug="sample",
            form_config={},
            submission_id="abc",
            submission_data={},
            submission={"submission_id": "abc", "form_slug": "sample"},
            pdf_filename="sample-abc.pdf",
        )

    assert storage.files == {}
    assert repository.updated == []


def test_submission_pdf_failure_is_persisted_and_retry_is_idempotent(monkeypatch, caplog):
    class Repository:
        supports_file_metadata = True
        session_factory = object()

        def __init__(self):
            self.row = None
            self.claim_token = ""
            self.workflow_events = []

        def create(self, submission):
            self.row = {**submission, "id": 1}
            submission["id"] = 1
            return submission["submission_id"]

        def update(self, submission_id, updates):
            assert self.row and self.row["submission_id"] == submission_id
            self.row.update(updates)
            return True

        def get_by_id(self, submission_id):
            return dict(self.row) if self.row and self.row["submission_id"] == submission_id else None

        def claim_document_operation(self, submission_id, step_id, token):
            if self.claim_token or not self.row or not self.row.get("data_json", {}).get("_pdf_generation_retry"):
                return False
            self.claim_token = token
            return True

        def release_document_operation(self, submission_id, token):
            if self.claim_token == token:
                self.claim_token = ""

        def record_workflow_event(self, submission_id, event):
            self.workflow_events.append((submission_id, event))

    class Compliance:
        def build_unversioned_snapshots(self, *_args, **_kwargs):
            return []

        def record_submission_acceptances(self, **_kwargs):
            return None

    class Qualification:
        def field_catalog(self, _config):
            return []

        def evaluate(self, *_args, **_kwargs):
            return {"failed_conditions": []}

    class Attachments:
        calls = 0

        def validate_uploads(self, *_args, **_kwargs):
            return [], {}

        def persist(self, **_kwargs):
            self.calls += 1

    class Workflow:
        calls = 0

        def __init__(self):
            self.dispatched_events = []

        def dispatch_persisted_workflow_event(self, submission_id, *, source):
            self.dispatched_events.append((submission_id, source))

        def enter_submission_review(self, _submission, _config):
            self.calls += 1

    class Mail:
        received = 0

        def dispatch_submission_received(self, _submission_id, **_kwargs):
            self.received += 1

    class Metadata:
        calls = 0

        def record_generated_document(self, **_kwargs):
            self.calls += 1
            return True
    class Sla:
        calls = 0

        def initialize_submission(self, *_args, **_kwargs):
            self.calls += 1

    class Assignment:
        calls = 0

        def auto_assign_created(self, *_args, **_kwargs):
            self.calls += 1

    repository = Repository()
    storage = TransactionalPdfStorage()
    workflow = Workflow()
    mail = Mail()
    metadata = Metadata()
    sla = Sla()
    assignment = Assignment()
    document_storage = DocumentStorageService()
    service = SubmissionService(
        repository,
        storage=storage,
        workflow_service=workflow,
        document_service=SimpleNamespace(
            document_storage_service=document_storage,
            build_download_url=lambda _submission, filename: f"/download/{filename}",
        ),
        mail_dispatch_service=mail,
        submission_document_service=metadata,
        qualification_condition_service=Qualification(),
        compliance_service=Compliance(),
        submission_attachment_service=Attachments(),
        submission_assignment_service=assignment,
        workflow_sla_service=sla,
    )
    monkeypatch.setattr(service, "validate_form", lambda *_args, **_kwargs: {
        "values": {"participant_note": "DANE-WRAZLIWE-TEST"},
        "mapped_submission": {},
        "attachments": [],
        "errors": {},
        "map_meta": {"saved_fields": [], "skipped_fields": []},
    })
    render_fails = {"value": True}

    def render(*_args, **_kwargs):
        if render_fails["value"]:
            raise RuntimeError("renderer unavailable")
        return b"%PDF-1.4\nretry"

    monkeypatch.setattr(service, "_render_form_pdf_bytes", render)
    app = Flask(__name__)
    app.secret_key = "test"
    app.add_url_rule(
        "/upload-signed/<slug>/<submission_id>",
        endpoint="documents.upload_signed_pdf",
        view_func=lambda slug, submission_id: "",
        methods=["POST"],
    )
    form_config = {"title": "Sample", "fields": [], "workflow": {"initial_step": "submission"}}

    with app.test_request_context("/"), caplog.at_level(logging.ERROR):
        first = service.submit_form("sample", form_config, {}, submission_id="abc")

    assert first["ok"] is True
    assert first["result"]["processing_pending"] is True
    assert first["result"]["can_continue"] is False
    assert repository.row["process_status"] == "PDF_GENERATION_FAILED"
    assert repository.row["pdf_filename"] == ""
    assert workflow.calls == 0
    assert mail.received == 0
    assert metadata.calls == 0
    assert sla.calls == 0
    assert assignment.calls == 0
    assert "error_type=RuntimeError" in caplog.text
    assert "DANE-WRAZLIWE-TEST" not in caplog.text

    render_fails["value"] = False
    with app.test_request_context("/"):
        retried = service.retry_form_pdf_generation("abc", form_config)

    assert retried["processing_pending"] is False
    assert retried["pdf_filename"] == "sample-abc.pdf"
    assert repository.row["process_status"] == "FORM_SUBMITTED"
    assert repository.row["pdf_filename"] == "sample-abc.pdf"
    assert "_pdf_generation_retry" not in repository.row["data_json"]
    assert len(storage.files) == 1
    assert metadata.calls == 1
    assert workflow.calls == 1
    assert mail.received == 1
    assert sla.calls == 1
    assert assignment.calls == 1

    with pytest.raises(ValueError, match="nie oczekuje"):
        service.retry_form_pdf_generation("abc", form_config)
    assert len(storage.files) == 1
    assert metadata.calls == 1

    repository.row["process_status"] = "RETURNED_FOR_CORRECTION"
    repository.row["workflow_step"] = "returned_for_correction"
    repository.row["workflow_stage"] = "returned_for_correction"
    repository.row["data_json"] = {
        **repository.row["data_json"],
        "_correction_history": [{
            "previous_status": "FORM_SUBMITTED",
            "previous_step": "submission",
        }],
    }
    render_fails["value"] = True
    with app.test_request_context("/correction", method="POST"):
        correction = service.submit_correction_form(
            "sample",
            form_config,
            {},
            submission_id="abc",
            access_token=repository.row["access_token"],
        )

    assert correction["ok"] is True
    assert correction["result"]["processing_pending"] is True
    assert repository.row["process_status"] == "PDF_GENERATION_FAILED"
    retry_state = repository.row["data_json"]["_pdf_generation_retry"]
    assert retry_state["continuation"] == "correction"
    assert "-korekta-" in retry_state["pdf_filename"]
    assert workflow.calls == 1
    assert mail.received == 1
    assert [event["source"] for _, event in repository.workflow_events] == ["submission_created"]
    assert ("abc", "submission_created") in workflow.dispatched_events

    render_fails["value"] = False
    with app.test_request_context("/"):
        correction_retry = service.retry_form_pdf_generation("abc", form_config)

    assert correction_retry["processing_pending"] is False
    assert correction_retry["pdf_filename"] == retry_state["pdf_filename"]
    assert repository.row["process_status"] == "FORM_SUBMITTED"
    assert "_pdf_generation_retry" not in repository.row["data_json"]
    assert workflow.calls == 2
    assert mail.received == 2
    assert [event["source"] for _, event in repository.workflow_events] == [
        "submission_created",
        "correction_resubmitted",
    ]
    assert sla.calls == 1
    assert assignment.calls == 1
    assert len(storage.files) == 2
    assert metadata.calls == 2


def test_pdf_retry_resumes_continuation_without_regenerating_pdf_after_process_crash(monkeypatch):
    class Repository:
        session_factory = object()

        def __init__(self):
            self.row = {
                "submission_id": "abc",
                "form_slug": "sample",
                "process_status": "PDF_GENERATION_FAILED",
                "workflow_step": "submission",
                "workflow_stage": "submission",
                "pdf_filename": "",
                "data_json": {
                    "participant_note": "value",
                    "_qualification": {"failed_conditions": []},
                    "_pdf_generation_retry": {
                        "operation_id": "11111111-1111-4111-8111-111111111111",
                        "pdf_filename": "sample-abc.pdf",
                        "previous_process_status": "FORM_SUBMITTED",
                        "previous_workflow_step": "submission",
                        "previous_workflow_stage": "submission",
                        "continuation": "submission",
                        "phase": "generation_pending",
                    },
                },
            }
            self.claim_token = ""

        def get_by_id(self, submission_id):
            return dict(self.row) if submission_id == "abc" else None

        def update(self, submission_id, updates):
            assert submission_id == "abc"
            self.row.update(updates)
            return True

        def claim_document_operation(self, submission_id, step_id, token):
            if self.claim_token or submission_id != "abc" or step_id != self.row["workflow_step"]:
                return False
            self.claim_token = token
            return True

        def release_document_operation(self, submission_id, token):
            if submission_id == "abc" and self.claim_token == token:
                self.claim_token = ""

    repository = Repository()
    service = SubmissionService(
        repository,
        storage=SimpleNamespace(),
        document_service=SimpleNamespace(
            build_download_url=lambda _submission, filename: f"/download/{filename}",
        ),
    )
    calls = {"generate": 0, "continue": 0}

    def generate(**kwargs):
        calls["generate"] += 1
        repository.update("abc", {"pdf_filename": kwargs["pdf_filename"]})
        kwargs["submission"]["pdf_filename"] = kwargs["pdf_filename"]

    def continue_after_pdf(*_args, **_kwargs):
        calls["continue"] += 1
        if calls["continue"] == 1:
            raise RuntimeError("worker stopped")
        return False

    monkeypatch.setattr(service, "_generate_form_pdf", generate)
    monkeypatch.setattr(service, "_continue_submission_after_pdf", continue_after_pdf)
    app = Flask(__name__)
    app.secret_key = "test"
    app.add_url_rule(
        "/upload-signed/<slug>/<submission_id>",
        endpoint="documents.upload_signed_pdf",
        view_func=lambda slug, submission_id: "",
        methods=["POST"],
    )

    with app.test_request_context("/"):
        with pytest.raises(RuntimeError, match="worker stopped"):
            service.retry_form_pdf_generation("abc", {"title": "Sample"})

    marker = repository.row["data_json"]["_pdf_generation_retry"]
    assert marker["phase"] == "continuation_pending"
    assert repository.row["process_status"] == "FORM_SUBMITTED"
    assert repository.row["pdf_filename"] == "sample-abc.pdf"
    assert calls == {"generate": 1, "continue": 1}
    assert repository.claim_token == ""

    with app.test_request_context("/"):
        result = service.retry_form_pdf_generation("abc", {"title": "Sample"})

    assert result["pdf_filename"] == "sample-abc.pdf"
    assert calls == {"generate": 1, "continue": 2}
    assert "_pdf_generation_retry" not in repository.row["data_json"]


def test_pdf_continuation_qualification_effects_reuse_event_and_audit_keys():
    class Repository:
        def __init__(self):
            self.events = {}

        def update(self, _submission_id, _updates):
            return True

        def record_workflow_event_once(self, submission_id, event, *, idempotency_key):
            self.events.setdefault(idempotency_key, (submission_id, event))
            return True

    class Audit:
        def __init__(self):
            self.event_ids = []

        def log_event(self, *_args, **kwargs):
            self.event_ids.append(kwargs["event_id"])

    repository = Repository()
    audit = Audit()
    service = SubmissionService(
        repository,
        storage=SimpleNamespace(),
        audit_log_service=audit,
    )
    evaluation = {
        "failed_conditions": [{
            "id": "age",
            "field_name": "age",
            "field_label": "Wiek",
            "actual_value": 17,
            "expected_value": 18,
            "failure_action": "auto_reject",
        }]
    }
    operation_id = "11111111-1111-4111-8111-111111111111"

    for _ in range(2):
        submission = {
            "submission_id": "abc",
            "form_slug": "sample",
            "process_status": "FORM_SUBMITTED",
            "workflow_step": "submission",
        }
        service._auto_reject_submission(
            submission,
            evaluation,
            operation_id=operation_id,
        )

    assert len(repository.events) == 1
    assert len(set(audit.event_ids)) == 1


def test_pdf_failure_marker_survives_database_outage_after_operation_started():
    class Repository:
        def __init__(self):
            self.calls = 0
            self.row = {
                "submission_id": "abc",
                "form_slug": "sample",
                "process_status": "FORM_SUBMITTED",
                "workflow_step": "submission",
                "workflow_stage": "submission",
                "data_json": {"participant_note": "private"},
            }

        def update(self, submission_id, updates):
            assert submission_id == "abc"
            self.calls += 1
            if self.calls > 1:
                raise ConnectionError("database unavailable")
            self.row.update(updates)
            return True

    repository = Repository()
    service = SubmissionService(repository, storage=SimpleNamespace())

    service._prepare_pdf_generation_retry(
        repository.row,
        pdf_filename="sample-abc.pdf",
        continuation="submission",
    )
    persisted_marker = dict(repository.row["data_json"]["_pdf_generation_retry"])

    with pytest.raises(ConnectionError, match="database unavailable"):
        service._mark_pdf_generation_failed(
            repository.row,
            pdf_filename="sample-abc.pdf",
            error=RuntimeError("renderer failed"),
        )

    assert repository.row["process_status"] == "PDF_GENERATION_FAILED"
    assert repository.row["data_json"]["_pdf_generation_retry"] == persisted_marker
    assert persisted_marker["previous_process_status"] == "FORM_SUBMITTED"


def test_required_audit_failure_removes_only_new_incomplete_submission(monkeypatch):
    class Repository:
        def __init__(self):
            self.row = None

        def create(self, submission):
            self.row = dict(submission)
            return submission["submission_id"]

    class Compliance:
        def __init__(self, repository):
            self.repository = repository
            self.removed = []

        def build_unversioned_snapshots(self, *_args, **_kwargs):
            return []

        def remove_incomplete_submission(self, submission_id):
            self.removed.append(submission_id)
            if self.repository.row and self.repository.row["submission_id"] == submission_id:
                self.repository.row = None

    class Audit:
        def log_event(self, *_args, **_kwargs):
            raise OSError("nextcloud unavailable")

    repository = Repository()
    compliance = Compliance(repository)
    service = SubmissionService(
        repository,
        storage=SimpleNamespace(ensure_form_output_structure=lambda _slug: None),
        compliance_service=compliance,
        audit_log_service=Audit(),
    )
    monkeypatch.setattr(service, "validate_form", lambda *_args, **_kwargs: {
        "values": {"name": "Jan"},
        "mapped_submission": {},
        "attachments": [],
        "errors": {},
        "map_meta": {"saved_fields": [], "skipped_fields": []},
    })

    with pytest.raises(OSError, match="nextcloud unavailable"):
        service.submit_form(
            "sample",
            {"title": "Sample", "fields": []},
            {},
            submission_id="audit-failed",
        )

    assert compliance.removed == ["audit-failed"]
    assert repository.row is None


def test_document_signing_service_rejects_unreadable_signature(tmp_path):
    signing_service = DocumentSigningService(
        storage=DummyStorage(),
        submission_repository=DummyRepository(metadata=None),
        submission_service=SimpleNamespace(build_signed_pdf_filename=lambda slug, submission_id: "signed.pdf"),
        verifier=lambda path: {
            "is_signed": False,
            "validation_status": "ERROR",
            "result": "VERIFICATION_ERROR",
            "reason_code": "PDF_READ_ERROR",
        },
    )
    uploaded_file = SimpleNamespace(
        filename="signed.pdf",
        mimetype="application/pdf",
        read=lambda: b"%PDF-1.4\nsigned",
    )

    with pytest.raises(ValueError, match="Nie udało się ustalić obecności podpisu"):
        signing_service.upload_signed_submission_pdf(
            slug="sample", submission_id="abc", uploaded_file=uploaded_file, temp_dir=tmp_path
        )


def test_document_signing_service_blocks_continuation_pending_pdf(tmp_path):
    repository = SimpleNamespace(
        get_by_id=lambda _submission_id: {
            "process_status": "FORM_SUBMITTED",
            "data_json": {
                "_pdf_generation_retry": {
                    "phase": "continuation_pending",
                    "pdf_filename": "sample.pdf",
                }
            },
        }
    )
    signing_service = DocumentSigningService(
        storage=DummyStorage(),
        submission_repository=repository,
        submission_service=SimpleNamespace(build_signed_pdf_filename=lambda *_args: "signed.pdf"),
    )
    uploaded_file = SimpleNamespace(
        filename="signed.pdf",
        mimetype="application/pdf",
        read=lambda: b"%PDF-1.4\nsigned",
    )

    with pytest.raises(ValueError, match="nie jest jeszcze gotowy"):
        signing_service.upload_signed_submission_pdf(
            slug="sample",
            submission_id="abc",
            uploaded_file=uploaded_file,
            temp_dir=tmp_path,
        )


def test_document_metadata_read_failure_is_not_reported_as_empty_in_database_mode():
    class Repository:
        supports_file_metadata = True

        def list_submission_files(self, _submission_id):
            raise ConnectionError("database unavailable")

        def get_document_by_type(self, *_args):
            raise ConnectionError("database unavailable")

        def get_submission_file_for_document(self, *_args, **_kwargs):
            raise ConnectionError("database unavailable")

    service = SubmissionDocumentService(submission_repository=Repository())

    with pytest.raises(ConnectionError, match="database unavailable"):
        service.list_documents("abc")
    with pytest.raises(ConnectionError, match="database unavailable"):
        service.get_document_by_type("abc", "form_pdf")
    with pytest.raises(ConnectionError, match="database unavailable"):
        service.get_document_file("abc", document_type="form_pdf")


def test_document_metadata_read_failure_remains_soft_for_legacy_repository():
    class Repository:
        supports_file_metadata = False

        def list_submission_files(self, _submission_id):
            raise ConnectionError("legacy storage unavailable")

    service = SubmissionDocumentService(submission_repository=Repository())

    assert service.list_documents("abc") == []


def test_document_signing_service_delegates_declaration_and_agreement_uploads():
    calls = []

    class DocumentServiceStub:
        def upload_signed_document(self, *args, **kwargs):
            calls.append((args, kwargs))
            return {"is_signed": True, "is_valid": True}

    service = DocumentSigningService(document_service=DocumentServiceStub())
    result = service.upload_signed_document(
        submission={"submission_id": "abc"},
        document_id="declaration",
        uploaded_file=SimpleNamespace(filename="deklaracja.pdf"),
        instance_id="training-1",
    )

    assert result == {"is_signed": True, "is_valid": True}
    assert calls[0][0][1] == "declaration"
    assert calls[0][1]["instance_id"] == "training-1"


def test_declaration_flow_saves_additional_fields_and_legacy_status():
    repository = DummyRepository(metadata=None)
    submission = {"submission_id": "abc", "form_slug": "sample", "row": {"data_json": "{}"}}
    form_config = {
        "fields": [
            {
                "type": "text",
                "name": "post_acceptance_note",
                "label": "Dodatkowa informacja",
                "required": True,
                "stage": "after_officer_acceptance",
            }
        ]
    }

    result = DeclarationFlowService().save_additional_fields(
        submission_id="abc",
        submission=submission,
        form_config=form_config,
        form_data={"post_acceptance_note": "Gotowe"},
        submission_repository=repository,
    )

    assert result.success is True
    assert repository.updated[0][1]["post_acceptance_note"] == "Gotowe"
    assert repository.updated[0][1]["additional_fields_completed"] == "Tak"
    assert repository.updated[0][1]["process_status"] == "additional_fields_completed"


def test_declaration_flow_generates_pdf_without_training_selection():
    from services.documents.declaration_template_context_service import build_declaration_render_context
    current = [{"id": "current", "name": "Aktualne szkolenie", "price": 100}]
    rendered = build_declaration_render_context({"selected_trainings": current})
    assert [item["id"] for item in rendered["selected_trainings"]] == ["current"]
    assert rendered["selected_trainings"][0]["name"] == "Aktualne szkolenie"
    assert rendered["selected_trainings_normalized"] == rendered["selected_trainings"]
    repository = DummyRepository(metadata=None)
    document_service = FakeDocumentService()
    submission = {
        "submission_id": "abc",
        "form_slug": "sample",
        "row": {"selected_trainings": json.dumps([{"id": "old", "name": "Stare", "price": 3000}])},
    }
    declaration_config = {
        "id": "declaration",
        "enabled": True,
        "fields": [
            {
                "type": "training_selection",
                "name": "selected_trainings",
                "required": True,
                "catalog": [
                    {"id": "s1", "name": "Szkolenie 1", "price": 6200},
                    {"id": "s2", "name": "Szkolenie 2", "price": 800},
                ],
            }
        ],
    }
    form_config = {
        "documents": [
            {
                "id": "declaration",
                "enabled": True,
                "fields": [
                    {
                        "type": "training_selection",
                        "name": "selected_trainings",
                        "catalog": [{"id": "stale", "name": "Nieaktualne szkolenie", "price": 1}],
                    }
                ],
            }
        ]
    }

    result = DeclarationFlowService().handle_declaration_post(
        submission_id="abc",
        submission=submission,
        form_config=form_config,
        declaration_config=declaration_config,
        form_data=SimpleNamespace(getlist=lambda name: ["s1", "s2"], keys=lambda: ["selected_trainings"], get=lambda name: ""),
        rules_service=SimpleNamespace(apply_rules=lambda row, config, data: {}),
        submission_repository=repository,
        document_service=document_service,
        refresh_submission=lambda submission_id: {
            "submission_id": submission_id,
            "form_slug": "sample",
            "row": {"selected_trainings": json.dumps([{"id": "old", "name": "Stare", "price": 3000}])},
        },
    )

    assert result.success is True
    context_extra = document_service.generated_documents[0][1]["context_extra"]
    # Generating a declaration must not erase the current training snapshot.
    assert "selected_trainings" not in context_extra
    assert "selected_trainings_normalized" not in context_extra
    assert repository.updated[0][1].get("selected_trainings") is None


@pytest.mark.parametrize("failure", ["refresh", "generator", "empty_result"])
def test_declaration_flow_never_reports_generation_success_without_pdf(failure):
    repository = DummyRepository(metadata=None)
    generated = []

    def generate_document(*_args, **_kwargs):
        generated.append(True)
        if failure == "generator":
            raise RuntimeError("PDF conversion failed")
        return {} if failure == "empty_result" else {"filename": "declaration.pdf"}

    result = DeclarationFlowService().handle_declaration_post(
        submission_id="synthetic", submission={"row": {"form_slug": "sample", "data_json": {}}},
        form_config={"fields": []}, declaration_config={"id": "declaration", "fields": []},
        form_data={}, rules_service=SimpleNamespace(apply_rules=lambda *_args: {}),
        submission_repository=repository,
        document_service=SimpleNamespace(generate_document=generate_document),
        refresh_submission=lambda _id: None if failure == "refresh" else {"row": {"data_json": {}}},
    )
    assert result.success is False
    assert result.generated is None
    assert result.error_code == ("submission_refresh_failed" if failure == "refresh" else "generation_failed")
    assert len(generated) == (0 if failure == "refresh" else 1)


@pytest.mark.parametrize("submitted_value, force_expected", [("unchanged", False), ("changed", True)])
def test_declaration_flow_reuses_pdf_only_when_submitted_values_are_unchanged(
    submitted_value, force_expected
):
    calls = []
    row = {"form_slug": "sample", "data_json": {"answer": "unchanged"},
           "declaration_generated": "Tak", "declaration_filename": "existing.pdf"}
    result = DeclarationFlowService().handle_declaration_post(
        submission_id="synthetic", submission={"row": row}, form_config={"fields": []},
        declaration_config={"id": "declaration", "fields": [
            {"name": "answer", "label": "Odpowiedź", "type": "text", "required": True},
        ]}, form_data={"answer": submitted_value},
        rules_service=SimpleNamespace(apply_rules=lambda *_args: {}),
        submission_repository=DummyRepository(metadata=None),
        document_service=SimpleNamespace(generate_document=lambda *_args, **kwargs:
                                         calls.append(kwargs) or {"filename": "existing.pdf", "created": force_expected}),
        refresh_submission=lambda _id: {"row": dict(row)},
    )
    assert result.success is True
    assert calls[0]["force"] is force_expected


def test_declaration_form_uses_saved_values_for_conditional_validation():
    flow = DeclarationFlowService()
    row = {"form_slug": "sample", "data_json": {"choice": "yes", "answer": "saved"}}
    document = {"id": "declaration", "fields": [{"name": "answer", "label": "Odpowiedź",
                "type": "text", "required_if": {"field": "choice", "operator": "equals", "value": "yes"}}]}
    prepared = flow.prepare_declaration_form(submission={"row": row}, form_config={"fields": []},
                                             declaration_config=document)
    assert prepared.values["answer"] == "saved"
    generated = []
    result = flow.handle_declaration_post(
        submission_id="synthetic", submission={"row": row}, form_config={"fields": []},
        declaration_config=document, form_data={"answer": ""},
        rules_service=SimpleNamespace(apply_rules=lambda *_args: {}),
        submission_repository=DummyRepository(metadata=None),
        document_service=SimpleNamespace(generate_document=lambda *_args, **_kwargs: generated.append(True)),
        refresh_submission=lambda _id: {"row": dict(row)},
    )
    assert "answer" in result.errors
    assert generated == []


@pytest.mark.parametrize("answer", ["Tak", "Nie"])
def test_legacy_declaration_qualification_runs_after_save_and_preserves_history(answer):
    from services.submission_service import SubmissionService
    from flask import Flask

    row = {"submission_id": "abc", "form_slug": "sample", "process_status": "DECLARATION_READY",
           "workflow_step": "declaration", "data_json": json.dumps({
               "initial_answer": "preserved", "_qualification_history": [{"passed": True}],
           })}
    events = []
    sent = []
    repository = SimpleNamespace(
        get_by_id=lambda submission_id: dict(row),
        update=lambda submission_id, updates: row.update(updates) or True,
        record_workflow_event=lambda submission_id, event: events.append(event) or True,
    )
    def dispatch_rejection(submission_id, evaluation, **kwargs):
        sent.append(submission_id)
        return SimpleNamespace(status="sent", error_message=None)

    submission_service = SubmissionService(
        repository,
        mail_dispatch_service=SimpleNamespace(
            dispatch_auto_rejected_by_condition=dispatch_rejection
        ),
    )
    document_service = FakeDocumentService()
    document = {"id": "declaration", "enabled": True, "fields": [
        {"name": "adult", "type": "radio", "options": ["Tak", "Nie"], "required": True},
    ]}
    definition = {"fields": [{"name": "initial_answer", "type": "text"}], "documents": [document],
                  "qualification_conditions": {"enabled": True, "conditions": [
                      {"field_name": "adult", "operator": "equals", "expected_value": "Tak", "failure_action": "auto_reject"},
                  ]}}
    with Flask(__name__).app_context():
        result = DeclarationFlowService().handle_declaration_post(
            submission_id="abc", submission={"row": dict(row)}, form_config=definition,
            declaration_config=document, form_data={"adult": answer},
            rules_service=SimpleNamespace(apply_rules=lambda *args: {}), submission_repository=repository,
            document_service=document_service, refresh_submission=lambda submission_id: {"row": dict(row)},
            submission_service=submission_service,
        )
    assert result.success
    assert row["data_json"]["initial_answer"] == "preserved"
    assert row["data_json"]["adult"] == answer
    assert len(row["data_json"]["_qualification_history"]) == 2
    assert row["data_json"]["_qualification"]["passed"] is (answer == "Tak")
    assert (row["process_status"] == "AUTO_REJECTED") is (answer == "Nie")
    assert bool(document_service.generated_documents) is (answer == "Tak")
    assert sent == (["abc"] if answer == "Nie" else [])


def test_additional_stage_qualification_rejects_only_after_valid_save():
    from services.submission_service import SubmissionService

    row = {"submission_id": "abc", "form_slug": "sample", "process_status": "OFFICER_ACCEPTED",
           "data_json": {"initial_answer": "preserved"}}
    repository = SimpleNamespace(
        get_by_id=lambda submission_id: dict(row),
        update=lambda submission_id, updates: row.update(updates) or True,
        record_workflow_event=lambda *args: True,
    )
    submission_service = SubmissionService(repository)
    definition = {"fields": [
        {"name": "initial_answer", "type": "text"},
        {"name": "later_answer", "type": "radio", "options": ["Tak", "Nie"], "required": True,
         "stage": "after_officer_acceptance"},
    ], "qualification_conditions": {"enabled": True, "conditions": [
        {"field_name": "later_answer", "operator": "equals", "expected_value": "Tak", "failure_action": "auto_reject"},
    ]}}
    flow = DeclarationFlowService()
    invalid = flow.save_additional_fields(
        submission_id="abc", submission={"row": dict(row)}, form_config=definition, form_data={},
        submission_repository=repository, submission_service=submission_service,
    )
    assert not invalid.success
    assert row["process_status"] == "OFFICER_ACCEPTED"
    assert "_qualification_history" not in row["data_json"]
    saved = flow.save_additional_fields(
        submission_id="abc", submission={"row": dict(row)}, form_config=definition, form_data={"later_answer": "Nie"},
        submission_repository=repository, submission_service=submission_service,
    )
    assert saved.success
    assert row["process_status"] == "AUTO_REJECTED"
    assert row["data_json"]["initial_answer"] == "preserved"
    assert row["data_json"]["later_answer"] == "Nie"


def test_agreement_flow_generates_collection_with_today_by_default():
    document_service = FakeDocumentService()
    submission = {
        "submission_id": "abc",
        "form_slug": "sample",
        "row": {"declaration_signature_valid": "Tak", "selected_trainings": "[]"},
    }

    result = AgreementFlowService().generate_training_agreements(
        submission=submission,
        form_config={"documents": []},
        document_service=document_service,
        generated_date="2026-06-10",
    )

    assert result.success is True
    assert result.agreements == [{"filename": "umowa.pdf"}]
    assert document_service.generated_collections[0][1]["context_extra"] == {"generated_date": "2026-06-10"}


def test_agreement_flow_blocks_generation_until_declaration_is_signed():
    result = AgreementFlowService().generate_training_agreements(
        submission={"submission_id": "abc", "form_slug": "sample", "row": {"declaration_signature_valid": ""}},
        form_config={},
        document_service=FakeDocumentService(),
    )

    assert result.success is False
    assert result.error_code == "declaration_signature_required"


def test_agreement_flow_generates_only_new_training_and_preserves_previous_agreement():
    document_service = FakeDocumentService()
    previous = {
        "id": "python",
        "training_id": "python",
        "filename": "python.pdf",
        "signed_filename": "python-signed.pdf",
        "signature_valid": True,
    }
    submission = {
        "submission_id": "abc",
        "form_slug": "sample",
        "row": {
            "declaration_signature_valid": "Tak",
            "selected_trainings": json.dumps([
                {"id": "python", "name": "Python"},
                {"id": "excel", "name": "Excel"},
            ]),
            "training_agreements": json.dumps([previous]),
        },
    }
    # DocumentService keeps existing agreements itself (test_training_agreement_persistence).
    document_service.generate_documents_for_collection = lambda source, *args, **kwargs: (
        document_service.generated_collections.append(source)
        or [previous, {"id": "excel", "training_id": "excel", "filename": "excel.pdf"}]
    )

    result = AgreementFlowService().generate_training_agreements(
        submission=submission,
        form_config={"documents": []},
        document_service=document_service,
    )

    assert [item["id"] for item in result.agreements] == ["python", "excel"]
    assert result.agreements[0]["signed_filename"] == "python-signed.pdf"
    assert result.message == "Wygenerowano umowy: 1."
    assert document_service.generated_collections == [submission]


def test_agreement_flow_uses_nested_training_id_for_pending_generation():
    document_service = FakeDocumentService()
    previous = {"id": "agreement-python", "training": {"id": "python"},
                "filename": "python.pdf", "number": "A/1", "generated_at": "2026-01-01"}
    submission = {"submission_id": "abc", "form_slug": "sample", "row": {
        "declaration_signature_valid": "Tak",
        "selected_trainings": json.dumps([{"id": "python", "name": "Python"}, {"id": "excel", "name": "Excel"}]),
        "training_agreements": json.dumps([previous]),
    }}

    result = AgreementFlowService().generate_training_agreements(
        submission=submission, form_config={"documents": []}, document_service=document_service)

    assert result.message == "Wygenerowano umowy: 1."
    submission["row"]["selected_trainings"] = json.dumps([{"id": "python", "name": "Python"}])
    result = AgreementFlowService().generate_training_agreements(
        submission=submission, form_config={"documents": []}, document_service=document_service)
    assert result.agreements == [previous]
    assert len(document_service.generated_collections) == 1


def _agreement_view_for(items, *, process_status="AGREEMENT_READY", selected_trainings=None, row_extra=None):
    row = {
        "officer_decision": "TAK",
        "acceptance_required": "TAK",
        "declaration_required": "Tak",
        "declaration_signature_valid": "Tak",
        "agreement_required": "Tak",
        "agreement_generated": "Tak",
        "agreement_filename": items[0]["filename"] if items else "",
        "training_agreements": json.dumps(items),
        "selected_trainings": json.dumps(selected_trainings) if selected_trainings is not None else None,
        "process_status": process_status,
        **(row_extra or {}),
    }
    return DocumentViewService().build_documents_to_sign_result(
        submission_id="abc",
        submission={"submission_id": "abc", "form_slug": "sample", "form_title": "Sample", "row": row},
        form_config={},
        declaration={"enabled": False},
        process_state=SimpleNamespace(status=SimpleNamespace(value=process_status), can_generate_agreement=False),
        current_step=process_status,
        available_actions=[],
        documents_view={"documents": []},
        download_url_builder=lambda filename, signed=False: f"/{'signed' if signed else 'generated'}/{filename}",
        declaration_upload_url=None,
        generate_agreement_url="/generate",
        agreement_upload_url_builder=lambda agreement_id: f"/upload/{agreement_id}",
        agreement_upload_url="/upload",
        agreement_required=True,
        agreement_template_configured=True,
        status_labeler=lambda status, form: status,
        available_filenames={
            item.get(key) for item in items for key in ("filename", "signed_filename", "office_signed_filename") if item.get(key)
        },
    )


def test_training_agreement_view_tracks_pending_and_downloads_per_training():
    selected = [{"id": "python", "name": "Python"}, {"id": "excel", "name": "Excel"}]
    empty = _agreement_view_for([], selected_trainings=selected[:1])
    assert empty["can_generate_agreement"] is True
    assert [item["training_id"] for item in empty["agreement_items"]] == ["python"]
    assert empty["agreement_items"][0]["is_pending_generation"] is True

    python = {"id": "agreement-python", "training": {"id": "python"},
              "filename": "python.pdf", "number": "A/1", "generated_at": "2026-01-01"}
    pending = _agreement_view_for([python], selected_trainings=selected)
    by_training = {item["training_id"]: item for item in pending["agreement_items"]}
    assert pending["can_generate_agreement"] is True
    assert by_training["python"]["url"] == "/generated/python.pdf"
    assert by_training["excel"]["is_pending_generation"] is True

    excel = {"id": "excel", "training_id": "excel", "filename": "excel.pdf",
             "number": "B/1", "generated_at": "2026-01-02"}
    completed = _agreement_view_for([python, excel], selected_trainings=selected)
    assert completed["can_generate_agreement"] is False
    assert {item["url"] for item in completed["agreement_items"]} == {
        "/generated/python.pdf", "/generated/excel.pdf"}
    assert not any(item["is_pending_generation"] for item in completed["agreement_items"])


def test_training_agreement_view_distinguishes_generated_downloaded_uploaded_and_office_states():
    generated = _agreement_view_for([
        {"id": "generated", "filename": "generated.pdf", "participant_status": "agreement_generated"}
    ])["training_agreements"][0]
    assert generated["state_title"] == "Oczekuje na podpis uczestnika"
    assert generated["download_label"] == "Pobierz umowę PDF"
    assert generated["can_upload"] is False

    downloaded = _agreement_view_for([
        {"id": "downloaded", "filename": "downloaded.pdf", "participant_status": "agreement_waiting_for_beneficiary_signature", "agreement_downloaded": True}
    ], process_status="AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE")["training_agreements"][0]
    assert downloaded["state_title"] == "Oczekuje na podpis uczestnika"
    assert downloaded["status_label"] == "Oczekuje na podpis uczestnika"
    assert downloaded["download_label"] == "Pobierz ponownie umowę PDF"
    assert downloaded["can_upload"] is True

    uploaded = _agreement_view_for([
        {"id": "uploaded", "filename": "uploaded.pdf", "signed_filename": "uploaded-signed.pdf", "participant_status": "agreement_waiting_for_office_signature", "signature_valid": True, "is_locked": True}
    ], process_status="AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE")["training_agreements"][0]
    assert uploaded["state_title"] == "Oczekuje na podpis urzędu"
    assert uploaded["status_label"] == "Oczekuje na podpis urzędu"
    assert uploaded["can_upload"] is False
    assert uploaded["signed_url"] == "/signed/uploaded-signed.pdf"

    office = _agreement_view_for([
        {"id": "office", "filename": "office.pdf", "signed_filename": "office-beneficiary.pdf", "office_signed_filename": "office-final.pdf", "participant_status": "agreement_signed_by_office", "signature_valid": True, "is_locked": True}
    ], process_status="AGREEMENT_SIGNED_BY_OFFICE")["training_agreements"][0]
    assert office["state_title"] == "Umowa podpisana przez urząd"
    assert office["status_label"] == "Umowa podpisana przez urząd"
    assert office["final_url"] == "/signed/office-final.pdf"


def test_multiple_training_agreements_keep_independent_actions():
    result = _agreement_view_for([
        {"id": "locked", "filename": "locked.pdf", "signed_filename": "locked-signed.pdf", "participant_status": "agreement_uploaded_by_beneficiary", "signature_valid": True, "is_locked": True},
        {"id": "open", "filename": "open.pdf", "participant_status": "agreement_waiting_for_beneficiary_signature", "agreement_downloaded": True},
    ], process_status="AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE")
    states = {item["id"]: item for item in result["training_agreements"]}

    assert states["locked"]["can_upload"] is False
    assert states["locked"]["beneficiary_uploaded"] is True
    assert states["locked"]["status_label"] == "Oczekuje na podpis urzędu"
    assert states["open"]["can_upload"] is True
    assert states["open"]["state_title"] == "Oczekuje na podpis uczestnika"
    assert [item["id"] for item in result["uploadable_training_agreements"]] == ["open"]


def test_signed_training_does_not_hide_generation_for_new_selected_training():
    result = _agreement_view_for(
        [{
            "id": "python",
            "training_id": "python",
            "training_name": "Python",
            "filename": "python.pdf",
            "signed_filename": "python-signed.pdf",
            "participant_status": "agreement_uploaded_by_beneficiary",
            "signature_valid": True,
            "is_locked": True,
        }],
        process_status="AGREEMENT_SIGNED_BY_OFFICE",
        selected_trainings=[
            {"id": "python", "name": "Python"},
            {"id": "excel", "name": "Excel"},
        ],
        row_extra={
            "agreement_signature_valid": "Tak",
            "agreement_blocked": "Tak",
        },
    )
    states = {item["training_id"]: item for item in result["training_agreements"]}

    assert result["can_generate_agreement"] is True
    assert states["python"]["beneficiary_uploaded"] is True
    assert states["excel"]["state"] == "selected"
    assert states["excel"]["state_title"] == "Oczekuje na wygenerowanie umowy"
    assert states["excel"]["can_generate"] is True


def test_unselected_unsigned_training_agreement_is_hidden_from_public_items():
    result = _agreement_view_for(
        [
            {"id": "python", "training_id": "python", "filename": "python.pdf", "participant_status": "unselected"},
            {"id": "excel", "training_id": "excel", "filename": "excel.pdf", "participant_status": "agreement_waiting_for_beneficiary_signature", "agreement_downloaded": True},
        ],
        selected_trainings=[{"id": "excel", "name": "Excel"}],
        process_status="AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE",
    )

    assert [item["id"] for item in result["agreement_items"]] == ["excel"]
    assert [item["id"] for item in result["uploadable_training_agreements"]] == ["excel"]


def test_document_storage_uses_legacy_filename_fallback_only_without_metadata(caplog):
    storage = DummyStorage()
    service = DocumentStorageService()

    with caplog.at_level(logging.WARNING):
        payload = service.read_document_bytes(
            storage=storage,
            slug="sample",
            filename="../plik.pdf",
            metadata=None,
            submission_id="abc",
        )

    assert payload == b"%PDF legacy"
    assert storage.legacy_calls == [("sample", "plik.pdf")]
    assert "Legacy PDF lookup by filename" in caplog.text


def test_document_storage_blocks_path_traversal_in_metadata():
    with pytest.raises(DocumentStorageError):
        DocumentStorageService().read_document_bytes(
            storage=DummyStorage(),
            slug="sample",
            filename="plik.pdf",
            metadata={"storage_path": "output/sample/../secret.pdf"},
            submission_id="abc",
        )


def test_signed_document_service_rejects_non_pdf_bytes():
    with pytest.raises(SignedDocumentError):
        SignedDocumentService.validate_pdf_bytes(b"not a pdf")


def test_signed_document_filename_matches_legacy_format():
    assert build_signed_filename("Jan_Kowalski-deklaracja.pdf") == "Jan_Kowalski-deklaracja-signed.pdf"
    assert SignedDocumentService.build_signed_filename("") == "dokument-signed.pdf"


def test_pdf_render_service_uses_injected_template_renderer(tmp_path):
    calls = []

    def renderer(**kwargs):
        calls.append(kwargs["template_name"])
        kwargs["output_path"].write_bytes(b"%PDF-1.4\n")

    app = SimpleNamespace(config={"TEMP_DIR": tmp_path})
    payload = PdfRenderService(template_renderer=renderer).render_document_pdf_bytes(
        app=app,
        template_name="declaration_template.html",
        context={"name": "Jan"},
    )

    assert payload.startswith(b"%PDF")
    assert calls == ["declaration_template.html"]


def test_pdf_render_service_wraps_renderer_errors(tmp_path):
    def renderer(**kwargs):
        raise RuntimeError("boom")

    app = SimpleNamespace(config={"TEMP_DIR": tmp_path})
    with pytest.raises(PdfRenderError, match="Nie udalo sie wyrenderowac PDF"):
        PdfRenderService(template_renderer=renderer).render_document_pdf_bytes(
            app=app,
            template_name="declaration_template.html",
            context={},
        )


def test_document_view_model_exposes_backend_status_flags():
    view = DocumentViewService().build_documents_view(
        row={
            "process_status": "OFFICER_REJECTED",
            "declaration_filename": "deklaracja.pdf",
            "declaration_signature_valid": "Nie",
        },
        documents_config=[{"id": "declaration", "label": "Deklaracja"}],
        download_url_builder=lambda filename, signed=False: f"/downloads/{filename}",
    )

    assert view["is_rejected"] is True
    assert view["is_final"] is True
    assert view["documents"][0]["can_download"] is True
    assert view["documents"][0]["can_upload"] is True


def test_legacy_training_filename_wrapper_delegates(monkeypatch):
    monkeypatch.setenv("NEXTCLOUD_BASE_URL", "https://nextcloud.test")
    monkeypatch.setenv("NEXTCLOUD_USERNAME", "tester")
    monkeypatch.setenv("NEXTCLOUD_APP_PASSWORD", "secret")
    import legacy_app

    calls = []

    def fake_builder(pattern, row, training, sequence):
        calls.append((pattern, row["submission_id"], training["id"], sequence))
        return "delegated.pdf"

    monkeypatch.setattr(
        legacy_app.legacy_document_generation_service,
        "build_training_agreement_filename",
        fake_builder,
    )

    assert legacy_app.build_training_agreement_filename("x", {"submission_id": "abc"}, {"id": "excel"}, 2) == "delegated.pdf"
    assert calls == [("x", "abc", "excel", 2)]


def test_declaration_orchestration_renders_saves_and_updates_legacy_fields():
    storage = DummyStorage()
    renderer = FakePdfRenderer()
    storage_service = FakeDocumentStorageService()
    row = {"submission_id": "abc", "imiona": "Jan", "nazwisko": "Kowalski"}
    submission = {"submission_id": "abc", "form_slug": "sample", "row": row}
    form_definition = {
        "title": "Form",
        "fields": [],
        "process": {
            "documents": {
                "declaration": {
                    "enabled": True,
                    "template": "Template/deklaracja.html",
                    "filename_pattern": "{first_name}_{last_name}-deklaracja.pdf",
                }
            }
        },
    }

    result = declaration_service.ensure_declaration_generated(
        submission,
        app=SimpleNamespace(config={"TEMP_DIR": "tmp"}),
        storage=storage,
        get_form_definition=lambda slug: form_definition,
        resolve_template_html=lambda path: "<html>Deklaracja</html>",
        resolve_pdf_image_url=lambda definition: None,
        pdf_render_service=renderer,
        document_storage_service=storage_service,
    )

    assert result == {"enabled": True, "filename": "Jan_Kowalski-deklaracja.pdf", "created": True}
    assert renderer.calls[0]["template_html"] == "<html>Deklaracja</html>"
    assert storage_service.saved[0]["filename"] == "Jan_Kowalski-deklaracja.pdf"
    assert storage.updated[0][2]["declaration_generated"] == "Tak"
    assert row["declaration_filename"] == "Jan_Kowalski-deklaracja.pdf"


def test_training_agreement_orchestration_generates_many_agreements_and_updates_legacy_json():
    storage = DummyStorage()
    renderer = FakePdfRenderer()
    storage_service = FakeDocumentStorageService()
    row = {
        "submission_id": "abc",
        "imiona": "Jan",
        "nazwisko": "Kowalski",
        "selected_trainings": json.dumps(
            [
                {"id": "excel", "name": "Excel", "price": 1200},
                {"id": "angielski", "name": "Angielski", "price": 1000},
            ]
        ),
    }
    submission = {"submission_id": "abc", "form_slug": "sample", "row": row}

    agreements = document_generation_service.generate_training_agreements_for_submission(
        submission,
        app=SimpleNamespace(config={"TEMP_DIR": "tmp"}),
        storage=storage,
        get_form_definition=lambda slug: {"title": "Form", "fields": []},
        get_training_agreement_config=lambda definition: {
            "enabled": True,
            "template": "Template/umowa.html",
            "filename_pattern": "{first_name}_{last_name}-{training_id}-umowa.pdf",
            "numbering": {"number_pattern": "{submission_id}/{agreement_sequence}/{generated_date}"},
        },
        parse_selected_trainings=lambda row: json.loads(row["selected_trainings"]),
        resolve_template_html=lambda path: "<html>Umowa</html>",
        resolve_pdf_image_url=lambda definition: None,
        generated_date="2026-06-09",
        pdf_render_service=renderer,
        document_storage_service=storage_service,
    )

    assert [item["number"] for item in agreements] == ["abc/1/2026-06-09", "abc/2/2026-06-09"]
    assert [item["filename"] for item in agreements] == [
        "Jan_Kowalski-excel-umowa.pdf",
        "Jan_Kowalski-angielski-umowa.pdf",
    ]
    assert [item["filename"] for item in json.loads(row["training_agreements"])] == [
        "Jan_Kowalski-excel-umowa.pdf",
        "Jan_Kowalski-angielski-umowa.pdf",
    ]
    assert len(storage_service.saved) == 2
    assert storage.updated[0][2]["agreement_generated"] == "Tak"


def test_legacy_declaration_and_agreement_wrappers_delegate(monkeypatch):
    monkeypatch.setenv("NEXTCLOUD_BASE_URL", "https://nextcloud.test")
    monkeypatch.setenv("NEXTCLOUD_USERNAME", "tester")
    monkeypatch.setenv("NEXTCLOUD_APP_PASSWORD", "secret")
    import legacy_app

    declaration_calls = []
    agreement_calls = []

    def fake_declaration(submission, **kwargs):
        declaration_calls.append((submission["submission_id"], kwargs["force"]))
        return {"created": True}

    def fake_agreements(submission, **kwargs):
        agreement_calls.append((submission["submission_id"], kwargs["generated_date"]))
        return [{"filename": "umowa.pdf"}]

    monkeypatch.setattr(legacy_app.legacy_declaration_service, "ensure_declaration_generated", fake_declaration)
    monkeypatch.setattr(
        legacy_app.legacy_document_generation_service,
        "generate_training_agreements_for_submission",
        fake_agreements,
    )

    submission = {"submission_id": "abc", "form_slug": "sample", "row": {}}

    assert legacy_app.ensure_declaration_generated(submission, force=True) == {"created": True}
    assert legacy_app.generate_training_agreements_for_submission(submission, "2026-06-09") == [{"filename": "umowa.pdf"}]
    assert declaration_calls == [("abc", True)]
    assert agreement_calls == [("abc", "2026-06-09")]


def test_legacy_declaration_form_definition_wrapper_delegates(monkeypatch):
    monkeypatch.setenv("NEXTCLOUD_BASE_URL", "https://nextcloud.test")
    monkeypatch.setenv("NEXTCLOUD_USERNAME", "tester")
    monkeypatch.setenv("NEXTCLOUD_APP_PASSWORD", "secret")
    import legacy_app

    calls = []

    def fake_definition(config):
        calls.append(config["form_title"])
        return {"title": "Delegated", "fields": []}

    monkeypatch.setattr(
        legacy_app.legacy_declaration_service,
        "build_declaration_form_definition",
        fake_definition,
    )

    assert legacy_app.build_declaration_form_definition({}, {"form_title": "Deklaracja"}) == {
        "title": "Delegated",
        "fields": [],
    }
    assert calls == ["Deklaracja"]


def test_legacy_pdf_adapter_respects_generate_document_pdf_bytes_monkeypatch(monkeypatch):
    monkeypatch.setenv("NEXTCLOUD_BASE_URL", "https://nextcloud.test")
    monkeypatch.setenv("NEXTCLOUD_USERNAME", "tester")
    monkeypatch.setenv("NEXTCLOUD_APP_PASSWORD", "secret")
    import legacy_app

    calls = []

    def fake_generate(**kwargs):
        calls.append(kwargs["template_name"])
        return b"%PDF patched"

    monkeypatch.setattr(legacy_app, "generate_document_pdf_bytes", fake_generate)

    payload = legacy_app.LegacyPdfRenderAdapter().render_document_pdf_bytes(
        app=SimpleNamespace(config={"TEMP_DIR": "tmp"}),
        template_name="legacy_template.html",
        context={},
    )

    assert payload == b"%PDF patched"
    assert calls == ["legacy_template.html"]


def test_document_generation_service_builds_document_number():
    assert document_generation_service.build_document_number(
        {"numbering": {"number_pattern": "{submission_id}/{agreement_sequence}/{generated_date}"}},
        submission_id="abc",
        sequence=3,
        generated_date="2026-06-09",
    ) == "abc/3/2026-06-09"
