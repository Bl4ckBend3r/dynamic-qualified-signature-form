import pytest

from repositories.submission_repository import CsvSubmissionRepository


class FakeStorage:
    def __init__(self):
        self.rows = {}

    def append_csv_row(self, slug, row):
        self.rows.setdefault(slug, []).append(dict(row))

    def read_csv_rows(self, slug):
        return list(self.rows.get(slug, []))

    def update_csv_row_by_submission_id(self, slug, submission_id, updates):
        for row in self.rows.get(slug, []):
            if row["submission_id"] == submission_id:
                row.update(updates)
                return True
        return False


def test_csv_submission_repository_crud():
    storage = FakeStorage()
    repository = CsvSubmissionRepository(storage)

    repository.create({"submission_id": "abc", "form_slug": "test", "email": "a@example.com"})

    assert repository.get_by_id("abc")["email"] == "a@example.com"
    assert repository.update("abc", {"email": "b@example.com"})
    assert repository.list_by_form("test")[0]["email"] == "b@example.com"


def test_submission_document_operation_lease_serializes_and_expires(tmp_path):
    pytest.importorskip("sqlalchemy")

    from database import create_session_factory
    from models import Base, FormSubmission
    from repositories.submission_repository import PostgresSubmissionRepository
    from sqlalchemy import create_engine

    database_url = f"sqlite:///{tmp_path / 'lease.db'}"
    Base.metadata.create_all(create_engine(database_url, future=True))
    session_factory = create_session_factory(database_url)
    repository = PostgresSubmissionRepository(database_url, session_factory=session_factory)
    repository.create({"submission_id": "lease-1", "form_slug": "sample", "form_name": "Sample"})

    assert repository.claim_submission_document_operation(
        "lease-1", "training-agreement-upload:a", "token-a", lease_seconds=900
    ) is True
    assert repository.claim_submission_document_operation(
        "lease-1", "training-agreement-upload:a", "token-b", lease_seconds=900
    ) is False

    with session_factory() as db:
        submission = db.query(FormSubmission).filter_by(submission_id="lease-1").one()
        states = dict(submission.document_states or {})
        states["document_operation_until"] = "0"
        submission.document_states = states
        db.commit()

    assert repository.claim_submission_document_operation(
        "lease-1", "training-agreement-upload:a", "token-b", lease_seconds=900
    ) is True


def test_submission_document_operation_claim_is_blocked_by_required_audit(tmp_path):
    pytest.importorskip("sqlalchemy")

    from database import create_session_factory
    from models import Base, FormSubmission
    from repositories.submission_repository import PostgresSubmissionRepository
    from sqlalchemy import create_engine

    database_url = f"sqlite:///{tmp_path / 'pending-audit.db'}"
    Base.metadata.create_all(create_engine(database_url, future=True))
    session_factory = create_session_factory(database_url)
    repository = PostgresSubmissionRepository(database_url, session_factory=session_factory)
    repository.create({"submission_id": "audit-1", "form_slug": "sample", "form_name": "Sample"})
    with session_factory() as db:
        submission = db.query(FormSubmission).filter_by(submission_id="audit-1").one()
        submission.data_json = {"_audit_pending": {"operation_id": "required-audit-op"}}
        db.commit()

    assert repository.claim_submission_document_operation(
        "audit-1", "training-agreement-upload:a", "token-a"
    ) is False


def test_postgres_repository_records_p4_dual_write_metadata(tmp_path):
    pytest.importorskip("sqlalchemy")

    from database import create_session_factory
    from models import Base, FormSubmission, SubmissionDecision, SubmissionFile, SubmissionWorkflowEvent
    from repositories.submission_repository import PostgresSubmissionRepository
    from sqlalchemy import create_engine

    database_url = f"sqlite:///{tmp_path / 'repo.db'}"
    engine = create_engine(database_url, future=True)
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(database_url)
    repository = PostgresSubmissionRepository(database_url, session_factory=session_factory)

    repository.create({"submission_id": "abc", "form_slug": "sample", "form_name": "Sample"})
    assert repository.record_file(
        "abc",
        {
            "filename": "deklaracja.pdf",
            "storage_path": "output/sample/deklaracje/deklaracja.pdf",
            "document_id": "declaration",
            "document_type": "declaration",
            "status": "generated",
            "signed": False,
            "signature_validation_result": {},
        },
    )
    assert repository.record_file(
        "abc",
        {
            "filename": "deklaracja-signed.pdf",
            "storage_path": "output/sample/deklaracje/deklaracja-signed.pdf",
            "document_id": "declaration",
            "document_type": "signed_declaration",
            "status": "signed",
            "signed": True,
            "signature_status": "valid",
            "signature_validation_result": {"is_signed": True},
        },
    )
    assert repository.record_workflow_event(
        "abc",
        {
            "previous_status": "FORM_SUBMITTED",
            "new_status": "OFFICER_ACCEPTED",
            "previous_step": "submission",
            "new_step": "officer_review",
            "actor_role": "system",
            "reason": "test",
            "source": "pytest",
        },
    )
    assert repository.record_decision(
        "abc",
        {
            "decision": "accepted",
            "justification": "OK",
            "previous_status": "FORM_SUBMITTED",
            "target_status": "OFFICER_ACCEPTED",
            "email_requested": True,
        },
    )

    with session_factory() as db:
        submission = db.query(FormSubmission).filter_by(submission_id="abc").one()
        files = db.query(SubmissionFile).filter_by(submission_id=submission.id).order_by(SubmissionFile.filename).all()
        assert len(files) == 2
        assert files[0].storage_path.startswith("output/sample/")
        signed_file = next(file for file in files if file.signed)
        assert signed_file.signature_validation_result == {"is_signed": True}
        assert db.query(SubmissionWorkflowEvent).filter_by(public_submission_id="abc").count() == 1
        assert db.query(SubmissionDecision).filter_by(public_submission_id="abc").one().decision == "accepted"


def test_record_file_keeps_training_and_revision_metadata_separate(tmp_path):
    from database import create_session_factory
    from models import Base, FormSubmission, SubmissionFile
    from repositories.submission_repository import PostgresSubmissionRepository
    from sqlalchemy import create_engine

    url = f"sqlite:///{tmp_path / 'separate-files.db'}"
    Base.metadata.create_all(create_engine(url))
    factory = create_session_factory(url)
    repository = PostgresSubmissionRepository(url, session_factory=factory)
    repository.create({"submission_id": "abc", "form_slug": "sample", "form_name": "Sample"})
    base = {"filename": "same.pdf", "document_id": "agreement",
            "document_type": "signed_agreement", "workflow_step_at_upload": "paper",
            "uploaded_by_source": "participant", "signed": True, "status": "signed"}
    variants = [
        {**base, "training_key": "excel", "storage_path": "path/excel-v1",
         "checksum_sha256": "1" * 64},
        {**base, "training_key": "python", "storage_path": "path/python",
         "checksum_sha256": "2" * 64},
        {**base, "training_key": "excel", "storage_path": "path/excel-v2",
         "checksum_sha256": "3" * 64},
    ]
    for metadata in variants:
        assert repository.record_file("abc", metadata)
    assert repository.record_file("abc", variants[0])  # Exact retry is idempotent.
    with factory() as db:
        submission = db.query(FormSubmission).filter_by(submission_id="abc").one()
        rows = db.query(SubmissionFile).filter_by(submission_id=submission.id).all()
        assert len(rows) == 3
        assert {(row.training_key, row.checksum_sha256) for row in rows} == {
            ("excel", "1" * 64), ("python", "2" * 64), ("excel", "3" * 64)}
