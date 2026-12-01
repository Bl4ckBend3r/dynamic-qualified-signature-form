import json
from hashlib import sha256
from types import SimpleNamespace

import pytest
from flask import Flask, render_template_string
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from models import Base, FormSubmission, SubmissionFile
from services.audit_log_service import AuditLogService
from services.document_service import DocumentService, normalize_selected_items
from services.document_naming_service import resolve_pdf_storage_path
from testing_support import InMemoryStorage


def test_document_context_exposes_selected_trainings_list():
    context = {}
    row = {
        "selected_trainings": json.dumps(
            [
                {"id": "excel", "name": "Excel", "price": 1200},
                {"id": "angielski", "name": "Angielski", "price": 900},
            ],
            ensure_ascii=False,
        )
    }

    DocumentService()._add_collection_context(context, row)

    assert [training["name"] for training in context["selected_trainings"]] == ["Excel", "Angielski"]
    assert context["selected_trainings_total"] == 2100


def test_forced_declaration_generation_preserves_existing_pdf_bytes(monkeypatch):
    class PdfStorage:
        output_dir = "output"

        def __init__(self):
            self.files = {}

        def pdf_storage_path(self, slug, filename, document_type=None, signed=None):
            return resolve_pdf_storage_path(
                output_dir=self.output_dir, slug=slug, filename=filename,
                document_type=document_type, signed=signed,
            )

        def exists(self, path):
            return path in self.files

        def save_pdf(self, slug, filename, pdf_bytes, document_type=None, signed=None):
            self.files[self.pdf_storage_path(slug, filename, document_type, signed)] = pdf_bytes

        def get_pdf_bytes(self, slug, filename):
            return self.files[self.pdf_storage_path(slug, filename, "declaration", False)]

        def read_bytes(self, path):
            return self.files[path]

        def delete(self, path, missing_ok=False):
            self.files.pop(path, None)

    storage = PdfStorage()
    old_path = storage.pdf_storage_path("form", "notice.pdf", "declaration", False)
    storage.files[old_path] = b"old PDF"
    recorded = []
    service = DocumentService(
        storage=storage,
        pdf_render_service=SimpleNamespace(render_document_pdf_bytes=lambda **kwargs: b"new PDF"),
        submission_document_service=SimpleNamespace(record_generated_document=lambda **kwargs: recorded.append(kwargs) or True),
    )
    monkeypatch.setattr(service, "get_document_by_id", lambda *args: {"id": "declaration", "enabled": True, "fields": []})
    monkeypatch.setattr(service, "build_filename_for_document", lambda *args: "notice.pdf")
    monkeypatch.setattr(service, "resolve_document_template", lambda *args: "<p>Declaration</p>")
    monkeypatch.setattr(service, "resolve_pdf_image_url", lambda *args: None)
    monkeypatch.setattr("services.document_service.build_document_pdf_context", lambda **kwargs: {})
    monkeypatch.setattr("services.document_service.build_declaration_render_context", lambda context, **kwargs: context)
    submission = {"submission_id": "SUB1", "form_slug": "form", "row": {
        "submission_id": "SUB1", "form_slug": "form", "data_json": {},
        "declaration_generated": "Tak", "declaration_filename": "notice.pdf",
    }}

    with Flask(__name__).app_context():
        generated = service.generate_document(submission, {"fields": []}, "declaration", force=True)

    assert generated["filename"] == "notice-2.pdf"
    assert storage.files[old_path] == b"old PDF"
    assert storage.files[recorded[0]["storage_path"]] == b"new PDF"
    assert recorded[0]["storage_path"] != old_path


@pytest.mark.parametrize("failure", ["storage", "metadata"])
def test_declaration_generation_failure_does_not_publish_partial_pdf(monkeypatch, failure):
    storage = InMemoryStorage({})
    metadata_calls = []
    service = DocumentService(
        storage=storage,
        submission_repository=SimpleNamespace(supports_file_metadata=True),
        pdf_render_service=SimpleNamespace(render_document_pdf_bytes=lambda **_kwargs: b"%PDF-1.4\n"),
        submission_document_service=SimpleNamespace(
            record_generated_document=lambda **kwargs: metadata_calls.append(kwargs) or failure != "metadata",
        ),
    )
    monkeypatch.setattr(service, "get_document_by_id", lambda *_args: {"id": "declaration", "enabled": True, "fields": []})
    monkeypatch.setattr(service, "build_filename_for_document", lambda *_args: "declaration.pdf")
    monkeypatch.setattr(service, "resolve_document_template", lambda *_args: "<p>Declaration</p>")
    monkeypatch.setattr(service, "resolve_pdf_image_url", lambda *_args: None)
    monkeypatch.setattr("services.document_service.build_document_pdf_context", lambda **_kwargs: {})
    monkeypatch.setattr("services.document_service.build_declaration_render_context", lambda context, **_kwargs: context)
    if failure == "storage":
        monkeypatch.setattr(storage, "save_pdf", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("storage failed")))
    submission = {"submission_id": "SUB1", "form_slug": "form", "row": {
        "submission_id": "SUB1", "form_slug": "form", "data_json": {},
    }}

    with Flask(__name__).app_context(), pytest.raises(Exception):
        service.generate_document(submission, {"fields": []}, "declaration")

    assert storage.saved_pdfs == {}
    assert submission["row"].get("declaration_generated") != "Tak"
    assert len(metadata_calls) == (0 if failure == "storage" else 1)


@pytest.mark.parametrize("source,document,expected", [
    ("html", {"template_source": "html", "template_html": "<p>Fresh HTML</p>"}, "Fresh HTML"),
    ("builder", {"template_source": "builder", "builder_document": {"version": 1,
        "blocks": [{"id": "body", "type": "paragraph", "content": "Fresh builder"}]}}, "Fresh builder"),
    ("docx", {"template_source": "docx", "template_metadata": {"storage_path": "current.docx"}}, "Fresh DOCX"),
])
def test_revision_uses_current_html_builder_or_docx_template(monkeypatch, source, document, expected):
    storage = InMemoryStorage({})
    recorded = []
    rendered = []
    service = DocumentService(storage=storage,
        pdf_render_service=SimpleNamespace(render_document_pdf_bytes=lambda **kwargs:
            rendered.append(kwargs["template_html"]) or b"%PDF-1.4\ncurrent\n%%EOF"),
        submission_document_service=SimpleNamespace(record_generated_document=lambda **kwargs:
            recorded.append(kwargs) or True, list_documents=lambda _id: []))
    monkeypatch.setattr(service, "get_document_by_id", lambda *_: {"id": "declaration", "enabled": True,
        "fields": [], **document})
    monkeypatch.setattr(service, "build_filename_for_document", lambda *_: "current.pdf")
    monkeypatch.setattr(service, "resolve_pdf_image_url", lambda *_: None)
    monkeypatch.setattr("services.document_service.build_document_pdf_context", lambda **kwargs: {})
    monkeypatch.setattr("services.document_service.build_declaration_render_context", lambda context, **kwargs: context)
    if source == "docx":
        monkeypatch.setattr("services.document_service.parse_stored_agreement_docx",
                            lambda *_: SimpleNamespace(html="<p>Fresh DOCX</p>"))
    submission = {"submission_id": "SUB1", "form_slug": "form", "data_json": {}}
    metadata = {"form_version_id": 2, "revision": 2, "template_hash": "new-template"}
    with Flask(__name__).app_context():
        generated = service.generate_document(submission, {"fields": []}, "declaration",
                                              revision_metadata=metadata)
    assert expected in rendered[0]
    assert "-v2-r2" in generated["filename"]
    assert recorded[0]["revision_metadata"] == metadata


@pytest.mark.parametrize(
    ("raw_value", "expected_names"),
    [
        ("Excel", ["Excel"]),
        (["Excel", "Angielski"], ["Excel", "Angielski"]),
        ([{"id": "excel", "name": "Excel", "price": 1200}], ["Excel"]),
        (json.dumps(["Excel", {"id": "angielski", "label": "Angielski"}]), ["Excel", "Angielski"]),
        ("", []),
        (None, []),
    ],
)
def test_normalize_selected_items_handles_mixed_training_values(raw_value, expected_names):
    normalized = normalize_selected_items(raw_value)

    assert [item["name"] for item in normalized] == expected_names
    assert all(isinstance(item, dict) for item in normalized)
    assert all({"name", "label", "value"}.issubset(item) for item in normalized)


@pytest.mark.parametrize(
    "raw_value",
    [
        "Excel",
        ["Excel", "Angielski"],
        [{"id": "excel", "name": "Excel", "price": 1200}],
        json.dumps(["Excel", {"id": "angielski", "label": "Angielski"}]),
        "",
        None,
    ],
)
def test_declaration_template_can_call_get_on_normalized_selected_trainings(app, raw_value):
    context = {}
    DocumentService()._add_collection_context(context, {"selected_trainings": raw_value})

    with app.test_request_context("/"):
        rendered = render_template_string(
            "{% for training in selected_trainings %}{{ training.get('name') }};{% endfor %}",
            **context,
        )

    assert "'str object' has no attribute 'get'" not in rendered


def test_collection_context_normalization_overrides_raw_context_extra_string():
    context = {"selected_trainings": "Excel"}
    render_row = {"selected_trainings": json.dumps([{"id": "excel", "name": "Excel", "price": 1200}])}

    context.update({"selected_trainings": render_row["selected_trainings"]})
    DocumentService()._add_collection_context(context, render_row)

    assert context["selected_trainings"][0]["id"] == "excel"
    assert context["selected_trainings"][0]["name"] == "Excel"
    assert context["selected_trainings"][0]["price"] == "1200.00"
    assert context["selected_trainings"][0]["price_formatted"].startswith("1 200,00")
    assert context["selected_trainings_normalized"] == context["selected_trainings"]
    assert context["selected_trainings_total"] == 1200


@pytest.mark.parametrize("document_type", ["agreement", "declaration"])
def test_production_template_resolution_uses_builder_inline_run_renderer(document_type):
    phrase = "Regulaminu projektu"
    builder_document = {
        "version": 1,
        "document_type": document_type,
        "blocks": [{
            "type": "paragraph",
            "runs": [
                {"text": "Treść przed "},
                {"text": phrase, "bold": True, "italic": True, "underline": True},
                {"text": " po treści."},
            ],
        }],
    }

    template = DocumentService().resolve_document_template({
        "id": document_type,
        "template_source": "builder",
        "builder_document": builder_document,
    })

    assert (
        '<strong><em><span class="document-text-underline">'
        f"{phrase}</span></em></strong>"
    ) in template


def test_manual_office_comparison_repairs_only_independently_proven_source(monkeypatch):
    import services.document_service as module

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    source = b"%PDF-1.7 accepted participant revision"
    final = source + b"\nsecond signed revision"
    digest = sha256(source).hexdigest()
    path = "output/form/participant/accepted.pdf"
    stored = {path: source}
    events = []
    app = Flask(__name__)
    app.extensions["services"] = SimpleNamespace(audit_log_service=AuditLogService(
        SimpleNamespace(append=lambda entry: events.append(entry))))
    monkeypatch.setattr(module, "compare_hashed_signed_prefix", lambda payload, size, checksum: (
        (True, "OK", "hashed_incremental_signature")
        if sha256(payload[:size]).hexdigest() == checksum and size < len(payload)
        else (False, "DOCUMENT_SOURCE_HASH_MISMATCH", "")))
    with Session(engine) as db:
        submission = FormSubmission(submission_id="public-1", form_slug="form", form_name="Form")
        db.add(submission)
        db.flush()
        file = SubmissionFile(
            submission_id=submission.id, public_submission_id=submission.submission_id,
            form_slug="form", document_id="agreement", document_type="signed_agreement",
            filename="accepted.pdf", storage_path=path, training_key="training-a",
            workflow_step_at_upload="paper", uploaded_by_source="participant",
            signed=True, status="signed", size_bytes=len(source), checksum_sha256="0" * 64,
            signature_validation_result={"result_code": "VALID_SIGNATURE",
                                         "upload_sha256": digest, "storage_sha256": digest},
        )
        db.add(file)
        db.commit()
        source_id, submission_pk = file.id, submission.id

    def files(_):
        with Session(engine) as db:
            item = db.get(SubmissionFile, source_id)
            return [{column.name: getattr(item, column.name) for column in item.__table__.columns}]

    service = DocumentService(
        storage=SimpleNamespace(read_bytes=lambda key: stored[key]),
        submission_repository=SimpleNamespace(session_factory=lambda: Session(engine)),
        submission_document_service=SimpleNamespace(list_documents=files),
    )
    row = {"id": submission_pk, "submission_id": "public-1", "form_slug": "form"}
    options = dict(document_id="agreement", step_id="paper", training_key="training-a",
                   source_file_id=source_id, allow_metadata_repair=True,
                   actor={"id": 7, "email": "admin@example.org"})
    with app.app_context():
        assert service.compare_office_signed_revision(row, "accepted.pdf", final, **options) == (
            True, "VALID", "OK", "repaired_hashed_incremental_signature")
        assert service.compare_office_signed_revision(
            row, "accepted.pdf", final, **{**options, "training_key": "training-b"})[:3] == (
                False, "ERROR", "DOCUMENT_SOURCE_METADATA_MISSING")
    with Session(engine) as db:
        item = db.get(SubmissionFile, source_id)
        assert item.checksum_sha256 == digest and item.size_bytes == len(source)
        assert "_audit_pending" not in (db.get(FormSubmission, submission_pk).data_json or {})
    assert [event["event_type"] for event in events] == ["OFFICE_SOURCE_METADATA_REPAIRED"]


def test_manual_office_comparison_rejects_unproven_hash_and_uses_saved_hash_prefix(monkeypatch):
    import services.document_service as module

    source = b"%PDF-1.7 original participant"
    final = source + b"\noffice revision"
    digest = sha256(source).hexdigest()
    candidate = dict(id=1, submission_id=3, public_submission_id="public-1", form_slug="form",
        filename="accepted.pdf", document_id="agreement", document_type="signed_agreement",
        workflow_step_at_upload="paper", training_key="training-a", uploaded_by_source="participant",
        status="signed", signed=True, storage_path="path", size_bytes=len(source),
        checksum_sha256="0" * 64, signature_validation_result={"result_code": "VALID_SIGNATURE"})
    storage = SimpleNamespace(read_bytes=lambda _: source)
    service = DocumentService(storage=storage,
        submission_document_service=SimpleNamespace(list_documents=lambda _: [candidate]))
    monkeypatch.setattr(module, "compare_hashed_signed_prefix", lambda payload, size, checksum: (
        (True, "OK", "hashed_incremental_signature")
        if sha256(payload[:size]).hexdigest() == checksum and size < len(payload)
        else (False, "DOCUMENT_SOURCE_HASH_MISMATCH", "")))
    row = {"id": 3, "submission_id": "public-1", "form_slug": "form"}
    options = dict(document_id="agreement", step_id="paper", training_key="training-a",
                   allow_metadata_repair=True, actor={"id": 7})
    assert service.compare_office_signed_revision(row, "accepted.pdf", final, **options)[:3] == (
        False, "ERROR", "DOCUMENT_SOURCE_HASH_MISMATCH")
    candidate["checksum_sha256"] = digest
    storage.read_bytes = lambda _: b"%PDF-1.7 other revision"
    assert service.compare_office_signed_revision(row, "accepted.pdf", final, **options) == (
        True, "VALID", "OK", "hashed_incremental_signature")
    assert service.compare_office_signed_revision(row, "accepted.pdf", b"%PDF-1.7 unrelated", **options)[:3] == (
        False, "ERROR", "DOCUMENT_SOURCE_HASH_MISMATCH")


def test_manual_office_comparison_requires_exact_source_id_when_revisions_share_name(monkeypatch):
    import services.document_service as module

    older = b"%PDF-1.7 older"
    current = b"%PDF-1.7 current"
    records = []
    for file_id, content in ((4, older), (9, current)):
        records.append(dict(id=file_id, submission_id=3, public_submission_id="public-1",
            form_slug="form", filename="same.pdf", document_id="agreement",
            document_type="signed_agreement", workflow_step_at_upload="paper",
            training_key="training-a", uploaded_by_source="participant", status="signed",
            signed=True, storage_path=f"path/{file_id}", size_bytes=len(content),
            checksum_sha256=sha256(content).hexdigest(),
            signature_validation_result={"result_code": "VALID_SIGNATURE"}))
    service = DocumentService(
        storage=SimpleNamespace(read_bytes=lambda path: {"path/4": older, "path/9": current}[path]),
        submission_document_service=SimpleNamespace(list_documents=lambda _: records))
    monkeypatch.setattr(module, "compare_pdf_revision", lambda source, final: (
        (True, "OK", "incremental_bytes_and_pdf") if final.startswith(source)
        else (False, "DOCUMENT_REVISION_MISMATCH", "")))
    row = {"id": 3, "submission_id": "public-1", "form_slug": "form"}
    options = dict(document_id="agreement", step_id="paper", training_key="training-a")
    assert service.compare_office_signed_revision(row, "same.pdf", current + b" office", **options)[:3] == (
        False, "ERROR", "DOCUMENT_SOURCE_METADATA_MISSING")
    assert service.compare_office_signed_revision(
        row, "same.pdf", current + b" office", source_file_id=9, **options)[:3] == (
            True, "VALID", "OK")
    assert service.compare_office_signed_revision(
        row, "same.pdf", current + b" office", source_file_id=4, **options)[:3] == (
            False, "INVALID", "DOCUMENT_REVISION_MISMATCH")
