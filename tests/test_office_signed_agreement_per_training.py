from types import SimpleNamespace
from hashlib import sha256
from io import BytesIO
from pypdf import PdfWriter
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from models import Base, EmailLog, Form, FormSubmission, SubmissionFile, SubmissionTraining, SubmissionWorkflowEvent
from services.office_signed_agreement_service import OfficeSignedAgreementService
from services.nextcloud_storage import NextcloudStorageError
from test_admin_panel import admin_app, create_form
from test_signature_verifier import signed_pdf_factory


class FakeStorage:
    output_dir = "output"

    def __init__(self, existing, bytes_by_path=None):
        self.existing = set(existing)
        self.bytes_by_path = bytes_by_path

    def exists(self, path):
        return path in self.existing

    def office_signed_agreement_directory(self, slug):
        return f"output/{slug}/pdf/umowy/podpisane_przez_urząd"

    def list_children(self, path):
        return [(item.rsplit("/", 1)[-1], False) for item in self.existing
                if item.startswith(f"{path}/") and item.count("/") == path.count("/") + 1]

    def read_bytes(self, path):
        if self.bytes_by_path is not None:
            if path not in self.bytes_by_path:
                raise FileNotFoundError(path)
            return self.bytes_by_path[path]
        return b"%PDF-1.7 test fixture"


def _verified_service(storage):
    # Metadata/assignment tests use a verifier stub; cryptographic integration
    # is exercised separately with a genuinely signed PDF below.
    return OfficeSignedAgreementService(storage, verifier=lambda data: {
        "validation_status": "PRESENT", "is_signed": True,
        "signatures": [{"integrity_ok": True, "cryptographically_valid": True,
                        "trusted": True, "revoked": False, "docmdp_ok": True}],
    })


def test_office_signed_files_are_registered_per_training_with_partial_result(monkeypatch):
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    folder = "output/sample/pdf/umowy/podpisane_przez_urząd"
    storage = FakeStorage({folder, f"{folder}/python-signed.pdf"})
    with Session(engine) as db:
        form = Form(slug="sample", name="Sample", training_selection_open=False)
        submission = FormSubmission(
            submission_id="public-1",
            form_slug="sample",
            form_name="Sample",
            access_token="token",
            process_status="AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE",
            workflow_step="AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE",
        )
        db.add_all([form, submission])
        db.flush()
        python_file = SubmissionFile(
            submission_id=submission.id,
            public_submission_id=submission.submission_id,
            form_slug="sample",
            document_id="training_agreement",
            document_type="signed_training_agreement",
            file_role="participant_signed",
            storage_provider="nextcloud",
            filename="python-signed.pdf",
            storage_path="output/sample/pdf/umowy/podpisane_przez_beneficjenta/python-signed.pdf",
            training_key="agreement-python",
            signed=True,
            status="signed",
        )
        excel_file = SubmissionFile(
            submission_id=submission.id,
            public_submission_id=submission.submission_id,
            form_slug="sample",
            document_id="training_agreement",
            document_type="signed_training_agreement",
            file_role="participant_signed",
            storage_provider="nextcloud",
            filename="excel-signed.pdf",
            storage_path="output/sample/pdf/umowy/podpisane_przez_beneficjenta/excel-signed.pdf",
            training_key="agreement-excel",
            signed=True,
            status="signed",
        )
        db.add_all([python_file, excel_file])
        db.flush()
        python = SubmissionTraining(
            submission_id=submission.id, training_id="python", training_name_snapshot="Python",
            training_price_snapshot="1000", status="agreement_waiting_for_office_signature",
            is_locked=True, agreement_id="agreement-python", agreement_file_id=python_file.id,
        )
        excel = SubmissionTraining(
            submission_id=submission.id, training_id="excel", training_name_snapshot="Excel",
            training_price_snapshot="1200", status="agreement_waiting_for_office_signature",
            is_locked=True, agreement_id="agreement-excel", agreement_file_id=excel_file.id,
        )
        future = SubmissionTraining(
            submission_id=submission.id, training_id="future", training_name_snapshot="Future",
            training_price_snapshot="800", status="selected", is_locked=False,
        )
        db.add_all([python, excel, future])
        db.flush()

        list_children = storage.list_children
        def unavailable(_path):
            raise NextcloudStorageError("temporary Nextcloud error")
        monkeypatch.setattr(storage, "list_children", unavailable)
        failed = _verified_service(storage).check(
            db, form, submission, actor=SimpleNamespace(id=1, email="admin@example.com", role="admin")
        )
        assert failed.found_count == 0 and failed.errors
        assert python.status == "agreement_waiting_for_office_signature"
        monkeypatch.setattr(storage, "list_children", list_children)
        result = _verified_service(storage).check(
            db, form, submission, actor=SimpleNamespace(id=1, email="admin@example.com", role="admin")
        )

        assert result.found_count == 1
        assert result.missing_filenames == ("excel-signed.pdf",)
        assert result.training_ids == ("agreement-python",)
        assert python.status == "agreement_signed_by_office"
        assert excel.status == "agreement_waiting_for_office_signature"
        assert submission.process_status == "AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE"
        final = db.query(SubmissionFile).filter_by(document_type="agreement_signed_by_office").one()
        assert final.training_key == "agreement-python"
        assert final.storage_path == f"{folder}/python-signed.pdf"
        event = db.query(SubmissionWorkflowEvent).filter_by(source="agreement_signed_by_office").one()
        assert event.side_effects["training_ids"] == ["python"]

        repeated = _verified_service(storage).check(
            db, form, submission, actor=SimpleNamespace(id=1, email="admin@example.com", role="admin")
        )
        assert repeated.found_count == 0
        assert repeated.already_confirmed == ("python-signed.pdf",)
        assert db.query(SubmissionFile).filter_by(document_type="agreement_signed_by_office").count() == 1


def test_office_signed_check_can_target_one_training_only():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    folder = "output/sample/pdf/umowy/podpisane_przez_urząd"
    storage = FakeStorage({folder, f"{folder}/python.pdf"})
    with Session(engine) as db:
        form = Form(slug="sample", name="Sample")
        submission = FormSubmission(submission_id="public-2", form_slug="sample", form_name="Sample", access_token="token")
        db.add_all([form, submission])
        db.flush()
        signed_file = SubmissionFile(
            submission_id=submission.id, public_submission_id=submission.submission_id, form_slug="sample",
            document_id="training_agreement", document_type="signed_training_agreement",
            file_role="participant_signed", storage_provider="nextcloud", filename="python.pdf",
            storage_path="beneficiary/python.pdf", training_key="python", signed=True, status="signed",
        )
        db.add(signed_file)
        db.flush()
        training = SubmissionTraining(
            submission_id=submission.id, training_id="python", training_name_snapshot="Python",
            training_price_snapshot="1000", status="agreement_uploaded_by_beneficiary",
            is_locked=True, agreement_id="python", agreement_file_id=signed_file.id,
        )
        db.add(training)
        db.flush()

        result = _verified_service(storage).check(
            db, form, submission, actor=SimpleNamespace(role="admin"), training_key="python"
        )

        assert result.expected_filenames == ("python.pdf",)
        assert result.found_count == 1
        assert training.status == "agreement_signed_by_office"


def test_cancelled_previous_office_file_does_not_block_new_agreement():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    folder = "output/sample/pdf/umowy/podpisane_przez_urząd"
    storage = FakeStorage({folder, f"{folder}/new.pdf"})
    with Session(engine) as db:
        form = Form(slug="sample", name="Sample")
        submission = FormSubmission(submission_id="public-reselect", form_slug="sample", form_name="Sample")
        db.add_all([form, submission])
        db.flush()
        source = SubmissionFile(
            submission_id=submission.id, public_submission_id=submission.submission_id,
            form_slug="sample", document_type="signed_training_agreement",
            filename="new.pdf", storage_path="beneficiary/new.pdf", training_key="python",
            signed=True, status="signed",
        )
        old_final = SubmissionFile(
            submission_id=submission.id, public_submission_id=submission.submission_id,
            form_slug="sample", document_type="agreement_signed_by_office",
            filename="old.pdf", storage_path="office/old.pdf", training_key="python",
            signed=True, status="cancelled",
        )
        db.add_all([source, old_final])
        db.flush()
        training = SubmissionTraining(
            submission_id=submission.id, training_id="python", training_name_snapshot="Python",
            training_price_snapshot="1000", status="agreement_waiting_for_office_signature",
            is_locked=True, agreement_id="python", agreement_file_id=source.id,
        )
        db.add(training)
        db.flush()

        result = _verified_service(storage).check(
            db, form, submission, actor=SimpleNamespace(role="admin"), training_key="python")

        assert result.found_count == 1
        assert training.status == "agreement_signed_by_office"
        assert old_final.status == "cancelled"


def test_office_signed_check_rejects_filename_conflict_between_trainings():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    folder = "output/sample/pdf/umowy/podpisane_przez_urząd"
    storage = FakeStorage({folder, f"{folder}/same.pdf"})
    with Session(engine) as db:
        form = Form(slug="sample", name="Sample")
        submission = FormSubmission(
            submission_id="public-conflict", form_slug="sample", form_name="Sample", access_token="token"
        )
        db.add_all([form, submission])
        db.flush()
        for index, training_id in enumerate(("python", "excel"), start=1):
            signed_file = SubmissionFile(
                submission_id=submission.id,
                public_submission_id=submission.submission_id,
                form_slug="sample",
                document_id="training_agreement",
                document_type="signed_training_agreement",
                file_role="participant_signed",
                storage_provider="nextcloud",
                filename="same.pdf",
                storage_path=f"beneficiary/{index}/same.pdf",
                training_key=training_id,
                signed=True,
            )
            db.add(signed_file)
            db.flush()
            db.add(SubmissionTraining(
                submission_id=submission.id,
                training_id=training_id,
                training_name_snapshot=training_id,
                training_price_snapshot="1000",
                status="agreement_waiting_for_office_signature",
                is_locked=True,
                agreement_id=training_id,
                agreement_file_id=signed_file.id,
            ))
        db.flush()

        result = _verified_service(storage).check(
            db, form, submission, actor=SimpleNamespace(role="admin")
        )

        assert result.found_count == 0
        assert len(result.errors) == 1
        assert "Konflikt nazwy same.pdf" in result.errors[0]
        assert db.query(SubmissionFile).filter_by(document_type="agreement_signed_by_office").count() == 0


def test_office_signed_check_rejects_same_filename_in_another_submission():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    filename = "Jan_Kowalski_umowa-Excel.pdf"
    folder = "output/sample/pdf/umowy/podpisane_przez_urząd"
    storage = FakeStorage({folder, f"{folder}/{filename}"})
    with Session(engine) as db:
        form = Form(slug="sample", name="Sample")
        first = FormSubmission(submission_id="public-a", form_slug="sample", form_name="Sample")
        other = FormSubmission(submission_id="public-b", form_slug="sample", form_name="Sample")
        db.add_all([form, first, other])
        db.flush()
        for submission in (first, other):
            source = SubmissionFile(submission_id=submission.id,
                public_submission_id=submission.submission_id, form_slug="sample",
                document_id="training_agreement", document_type="signed_training_agreement",
                filename=filename, storage_path=f"participant/{submission.submission_id}.pdf",
                training_key="excel", signed=True, status="signed")
            db.add(source)
            db.flush()
            db.add(SubmissionTraining(submission_id=submission.id, training_id="excel",
                training_name_snapshot="Excel", training_price_snapshot="1200",
                agreement_id="excel", agreement_file_id=source.id,
                status="agreement_waiting_for_office_signature", is_locked=True))
        db.flush()
        result = _verified_service(storage).check(
            db, form, first, actor=SimpleNamespace(role="admin"))
        assert result.found_count == 0 and result.errors
        assert db.query(SubmissionFile).filter_by(document_type="agreement_signed_by_office").count() == 0


def test_office_assignment_skips_source_comparison_when_it_is_disabled(signed_pdf_factory):
    participant = b"%PDF-1.7 participant"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    output = BytesIO()
    writer.write(output)
    final = signed_pdf_factory(output.getvalue(), 'other')
    filename = "Jan_Kowalski_umowa-Excel.pdf"
    folder = "output/sample/pdf/umowy/podpisane_przez_urząd"
    source_path = f"output/sample/pdf/umowy/podpisane/{filename}"
    final_path = f"{folder}/{filename}"

    def check(*, source_available=True, checksum=None, candidate=final, final_name=filename):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        Base.metadata.create_all(engine)
        files = {final_path: candidate}
        if source_available:
            files[source_path] = participant
        storage = FakeStorage({folder, f"{folder}/{final_name}"}, files)
        with Session(engine) as db:
            form = Form(slug="sample", name="Sample", training_selection_open=False)
            submission = FormSubmission(submission_id="public-real", form_slug="sample",
                form_name="Sample", access_token="token",
                process_status="AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE",
                workflow_step="AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE")
            db.add_all([form, submission])
            db.flush()
            source = SubmissionFile(submission_id=submission.id,
                public_submission_id=submission.submission_id, form_slug="sample",
                document_id="training_agreement", document_type="signed_training_agreement",
                filename=filename, storage_path=source_path, training_key="excel",
                signed=True, status="signed", size_bytes=len(participant),
                checksum_sha256=checksum if checksum is not None else sha256(participant).hexdigest())
            db.add(source)
            db.flush()
            training = SubmissionTraining(submission_id=submission.id, training_id="excel",
                training_name_snapshot="Excel", training_price_snapshot="1200",
                status="agreement_waiting_for_office_signature", is_locked=True,
                agreement_id="excel", agreement_file_id=source.id)
            db.add(training)
            db.flush()
            result = OfficeSignedAgreementService(storage).check(
                db, form, submission,
                actor=SimpleNamespace(id=1, email="admin@example.com", role="admin"))
            final_file = db.query(SubmissionFile).filter_by(document_type="agreement_signed_by_office").one_or_none()
            return result, final_file, training.status

    available, final_file, status = check()
    assert available.found_count == 1 and status == "agreement_signed_by_office"
    assert final_file.filename == filename
    assert final_file.checksum_sha256 == sha256(final).hexdigest()
    assert final_file.size_bytes == len(final)
    assert final_file.signature_validation_result["assignment_status"] == "EXACT_FILENAME_MATCH"
    assert final_file.signature_status == "present"
    assert final_file.signature_validation_result["result_code"] == "SIGNATURE_PRESENT"

    fallback, _, _ = check(source_available=False)
    assert fallback.found_count == 1
    wrong_hash, _, status = check(source_available=False, checksum="0" * 64)
    assert wrong_hash.found_count == 1 and status == "agreement_signed_by_office"
    wrong_name, _, _ = check(final_name="Jan_Kowalski_umowa-Python.pdf")
    assert wrong_name.found_count == 0 and wrong_name.missing_filenames == (filename,)

    invalid, _, status = check(source_available=False, candidate=b"%PDF-1.7 altered office document")
    assert invalid.found_count == 0 and status == "agreement_waiting_for_office_signature"
    malformed, _, status = check(candidate=b"not a PDF")
    assert malformed.found_count == 0 and status == "agreement_waiting_for_office_signature"


def test_final_download_uses_training_file_even_with_identical_filename(admin_app):
    from database import create_session_factory

    create_form(admin_app, slug="office-download")
    filename = "Jan_Kowalski_umowa-Excel.pdf"
    source_path = f"output/office-download/pdf/umowy/podpisane/{filename}"
    final_path = f"output/office-download/pdf/umowy/podpisane_przez_urząd/{filename}"
    storage = admin_app.extensions["services"].document_service.storage
    storage.write_bytes(source_path, b"participant")
    storage.write_bytes(final_path, b"office-final")
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        submission = FormSubmission(submission_id="office-download-public",
            form_slug="office-download", form_name="Office", access_token="secret-token")
        db.add(submission)
        db.flush()
        db.add(SubmissionTraining(submission_id=submission.id, training_id="excel",
            training_name_snapshot="Excel", training_price_snapshot="1200",
            agreement_id="excel", status="agreement_signed_by_office", is_locked=True))
        db.add_all([
            SubmissionFile(submission_id=submission.id, public_submission_id=submission.submission_id,
                form_slug=submission.form_slug, filename=filename, storage_path=source_path,
                document_id="training_agreement", document_type="signed_training_agreement",
                training_key="excel", signed=True, status="signed"),
            SubmissionFile(submission_id=submission.id, public_submission_id=submission.submission_id,
                form_slug=submission.form_slug, filename=filename, storage_path=final_path,
                document_id="training_agreement", document_type="agreement_signed_by_office",
                training_key="excel", signed=True, status="signed", size_bytes=12,
                signature_validation_result={"assignment_status": "EXACT_FILENAME_MATCH"},
                checksum_sha256=sha256(b"office-final").hexdigest()),
        ])
        db.commit()
    client = admin_app.test_client()
    path = "/downloads/office/office-download/office-download-public/excel"
    assert client.get(path).status_code == 404
    response = client.get(path, query_string={"token": "secret-token"})
    assert response.status_code == 200 and response.data == b"office-final"
    assert client.get(path.replace("/excel", "/other"),
                      query_string={"token": "secret-token"}).status_code == 404


def test_automatic_checker_registers_once_with_required_audit(admin_app, monkeypatch, signed_pdf_factory):
    import app as app_module
    import manage
    from database import create_session_factory

    create_form(admin_app, slug="office-auto")
    filename = "Jan_Kowalski_umowa-Excel.pdf"
    folder = "output/office-auto/pdf/umowy/podpisane_przez_urząd"
    storage = admin_app.extensions["services"].document_service.storage
    storage.write_bytes(folder, b"")
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    output = BytesIO()
    writer.write(output)
    office_pdf = signed_pdf_factory(output.getvalue(), 'other')
    storage.write_bytes(f"{folder}/{filename}", office_pdf)
    # The office signs the participant's file: the service compares both (SEC-001).
    storage.write_bytes("participant/office-auto.pdf", output.getvalue())
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        submission = FormSubmission(submission_id="office-auto-public",
            form_slug="office-auto", form_name="Office", access_token="token",
            email="participant@example.com",
            process_status="AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE",
            workflow_step="AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE")
        db.add(submission)
        db.flush()
        source = SubmissionFile(submission_id=submission.id,
            public_submission_id=submission.submission_id, form_slug=submission.form_slug,
            filename=filename, storage_path="participant/office-auto.pdf",
            document_id="training_agreement", document_type="signed_training_agreement",
            training_key="excel", signed=True, status="signed")
        db.add(source)
        db.flush()
        db.add(SubmissionTraining(submission_id=submission.id, training_id="excel",
            training_name_snapshot="Excel", training_price_snapshot="1200",
            agreement_id="excel", agreement_file_id=source.id,
            status="agreement_waiting_for_office_signature", is_locked=True))
        db.commit()
    monkeypatch.setattr(app_module, "create_app", lambda: admin_app)
    # A file that differs from the participant's agreement waits, however often the checker runs.
    participant_pdf = storage.read_bytes("participant/office-auto.pdf")
    storage.write_bytes("participant/office-auto.pdf", signed_pdf_factory(b"".join([participant_pdf]), "other").replace(b"200", b"300"))
    for _ in range(2):
        manage.check_office_agreements()
        with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
            held = db.query(SubmissionFile).filter_by(document_type="agreement_signed_by_office").one()
            assert (held.signed, held.signature_status) == (False, "pending_review")
            assert db.query(SubmissionTraining).one().status == "agreement_waiting_for_office_signature"
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        held = db.query(SubmissionFile).filter_by(document_type="agreement_signed_by_office").one()
        result = held.signature_validation_result
        held.signature_validation_result = {**result, "manual_review": {**result["manual_review"], "status": "confirmed"}}
        held.signature_status = "review_confirmed"
        db.commit()
    deliveries = []
    def smtp_sender(**kwargs):
        deliveries.append(kwargs)
        if len(deliveries) == 1:
            raise OSError("temporary SMTP error")
    monkeypatch.setattr(admin_app.extensions["services"].mail_dispatch_service, "smtp_sender", smtp_sender)
    audit_repository = admin_app.extensions["services"].audit_log_service.repository
    append = audit_repository.append
    failed = False
    def fail_once(entry):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("temporary audit storage error")
        return append(entry)
    monkeypatch.setattr(audit_repository, "append", fail_once)
    assert manage.check_office_agreements() == 1
    monkeypatch.setattr(audit_repository, "append", append)
    assert manage.check_office_agreements() == 0
    assert manage.check_office_agreements() == 0
    assert manage.check_office_agreements() == 0
    assert len(deliveries) == 2
    assert deliveries[0]["to_emails"] == ["participant@example.com"]
    assert deliveries[1]["attachments"][0]["content"] == office_pdf
    assert deliveries[1]["attachments"][0]["filename"] == filename
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        assert db.query(SubmissionFile).filter_by(document_type="agreement_signed_by_office", signed=True).count() == 1
        model = db.query(FormSubmission).filter_by(submission_id="office-auto-public").one()
        assert "_audit_pending" not in (model.data_json or {})
        final = db.query(SubmissionFile).filter_by(document_type="agreement_signed_by_office", signed=True).one()
        assert final.signature_validation_result["office_signed_email_sent"] is True
        logs = db.query(EmailLog).filter_by(event_type="agreement_signed_by_office").all()
        assert [item.status for item in logs] == ["failed", "sent"]
