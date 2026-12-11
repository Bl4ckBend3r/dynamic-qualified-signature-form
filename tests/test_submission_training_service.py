import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from models import Base, Form, FormSubmission, SubmissionFile, SubmissionTraining, SubmissionWorkflowEvent
from services.submission_training_service import (
    SubmissionTrainingService,
    TrainingSelectionError,
)
from services.audit_log_service import AuditLogService


FIELD = {
    "name": "selected_trainings",
    "required": True,
    "currency": "PLN",
    "max_total_amount": "5000",
    "catalog": [
        {"id": "python", "name": "Python", "price": "3000", "active": True},
        {"id": "excel", "name": "Excel", "price": "2000", "active": True},
        {"id": "inactive", "name": "Nieaktywne", "price": "100", "active": False},
    ],
}


@pytest.fixture()
def db():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def make_submission(db):
    submission = FormSubmission(
        submission_id="public-1",
        form_slug="sample",
        form_name="Sample",
        access_token="secret",
        officer_decision="TAK",
        declaration_generated="Tak",
        declaration_signed="Tak",
        declaration_signature_valid="Tak",
    )
    db.add(submission)
    db.flush()
    return submission


def test_selection_requires_signed_declaration_when_configured(db):
    form = Form(slug="sample", name="Sample", training_selection_open=True, definition_json={"documents": [{"id": "declaration", "fields": [{**FIELD, "type": "training_selection"}]}]})
    submission = make_submission(db)

    assert SubmissionTrainingService.can_select(form, submission) is True
    submission.declaration_signature_valid = "Nie"
    submission.officer_decision = ""
    submission.declaration_signed = ""
    assert SubmissionTrainingService.can_select(form, submission) is False
    submission.declaration_signature_valid = "Tak"
    form.training_selection_open = False
    assert SubmissionTrainingService.can_select(form, submission) is False


def test_locked_training_cannot_be_removed_and_counts_towards_limit(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python"])
    row = db.query(SubmissionTraining).one()
    row.is_locked = True
    row.status = "agreement_uploaded_by_beneficiary"

    summary = service.save(db, submission, FIELD, [])

    assert [item["id"] for item in summary["items"]] == ["python"]
    assert summary["limit_used"] == 3000
    assert json.loads(submission.selected_trainings)[0]["id"] == "python"


def test_removed_training_can_be_selected_again_without_reusing_agreement(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python"])
    row = db.query(SubmissionTraining).one()
    original_id = row.id
    row.status = "removed"
    submission.selected_trainings = "[]"
    submission.training_agreements = json.dumps([{
        "id": "python", "training_id": "python", "filename": "old.pdf",
        "number": "OLD/1", "signature_valid": True,
    }])
    old_file = SubmissionFile(
        submission_id=submission.id, public_submission_id=submission.submission_id,
        form_slug=submission.form_slug, document_type="training_agreement",
        training_key="python", filename="old.pdf", storage_path="archive/old.pdf",
        status="signed", signed=True,
    )
    db.add(old_file)
    old_generated = SubmissionFile(
        submission_id=submission.id, public_submission_id=submission.submission_id,
        form_slug=submission.form_slug, document_type="training_agreement",
        training_key="python", filename="generated-old.pdf",
        storage_path="archive/generated-old.pdf", status="generated", signed=False,
    )
    db.add(old_generated)
    db.flush()

    summary = service.save(db, submission, FIELD, ["python"])

    assert db.query(SubmissionTraining).count() == 1
    assert row.id == original_id and row.status == "selected" and not row.is_locked
    assert row.agreement_id == "" and row.agreement_file_id is None
    assert json.loads(submission.training_agreements) == []
    archived = db.query(SubmissionWorkflowEvent).filter_by(source="training_agreement_archived").one()
    assert archived.side_effects["agreements"][0]["number"] == "OLD/1"
    assert db.get(SubmissionFile, old_file.id).status == "signed"
    assert db.get(SubmissionFile, old_generated.id).status == "superseded"
    assert summary["limit_pending"] == 3000


def test_removed_training_reselection_obeys_current_price_and_capacity(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python"])
    row = db.query(SubmissionTraining).one()
    row.status = "removed"
    submission.selected_trainings = "[]"
    updated = {**FIELD, "catalog": [{**FIELD["catalog"][0], "price": "5500"}]}
    with pytest.raises(TrainingSelectionError, match="przekracza limit"):
        service.save(db, submission, updated, ["python"])
    with pytest.raises(TrainingSelectionError, match="Brak wolnych miejsc"):
        service.save(db, submission, FIELD, ["python"], {"python": {"available_seats": 0}})
    assert row.status == "removed"


def test_unselected_unsigned_training_stays_historical_and_is_not_reactivated_by_old_agreement(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python", "excel"])
    service.associate_generated_agreements(
        db, submission, [{"id": "agreement-python", "training_id": "python", "filename": "python.pdf"}]
    )

    summary = service.save(db, submission, FIELD, ["excel"])
    service.associate_generated_agreements(
        db, submission, [{"id": "agreement-python", "training_id": "python", "filename": "python.pdf"}]
    )
    row = db.query(SubmissionTraining).filter_by(training_id="python").one()
    summary = service.summary(db, submission, FIELD)

    assert row.status == "unselected"
    assert row.is_locked is False
    assert [item["id"] for item in summary["items"]] == ["excel"]
    assert summary["limit_used"] == 0
    assert summary["limit_pending"] == 2000
    assert summary["history_items"][0]["status_label"] == "Odznaczone przed podpisaniem umowy"
    assert summary["history_items"][0]["seat_occupied"] is False


def test_limit_validation_includes_locked_training(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python"])
    row = db.query(SubmissionTraining).one()
    row.is_locked = True

    with pytest.raises(TrainingSelectionError, match="przekracza limit"):
        service.save(db, submission, {**FIELD, "max_total_amount": "4000"}, ["excel"])


def test_uploading_agreement_locks_only_its_training(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python", "excel"])
    submission.training_agreements = json.dumps(
        [
            {"id": "agreement-python", "training": {"id": "python", "name": "Python", "price": "3000"}},
            {"id": "agreement-excel", "training": {"id": "excel", "name": "Excel", "price": "2000"}},
        ]
    )

    assert service.lock_for_agreement(db, submission, "agreement-python") is True

    rows = {row.training_id: row for row in db.query(SubmissionTraining).all()}
    assert rows["python"].is_locked is True
    assert rows["python"].agreement_id == "agreement-python"
    assert rows["excel"].is_locked is False
    event = db.query(SubmissionWorkflowEvent).filter_by(source="agreement_uploaded_by_beneficiary").one()
    assert event.side_effects["submission_training_id"] == rows["python"].id


def _prepare_required_audit_lock(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python"])
    submission.training_agreements = json.dumps([
        {"id": "agreement-python", "training_id": "python", "filename": "python.pdf"}
    ])
    submission.document_states = {
        "document_operation": "lease-token",
        "document_operation_key": "training-agreement-upload:agreement-python",
        "document_operation_until": "9999999999",
    }
    signed_file = SubmissionFile(
        submission_id=submission.id,
        public_submission_id=submission.submission_id,
        form_slug=submission.form_slug,
        document_id="training_agreement",
        document_type="signed_training_agreement",
        filename="python-signed.pdf",
        storage_path="output/sample/python-signed.pdf",
        checksum_sha256="abc123",
        signed=True,
    )
    db.add(signed_file)
    db.commit()
    return service, db.get(FormSubmission, submission.id), db.get(SubmissionFile, signed_file.id)


def test_training_lock_and_required_audit_marker_share_one_transaction(db):
    service, submission, signed_file = _prepare_required_audit_lock(db)

    marker = service.lock_for_agreement_with_required_audit(
        db,
        submission,
        "agreement-python",
        agreement_file=signed_file,
        verification={"result": "VALID_SIGNATURE", "signature_type": "mszafir"},
        submission_updates={
            "training_agreements": json.dumps([{
                "id": "agreement-python",
                "training_id": "python",
                "filename": "python.pdf",
                "signed_filename": "python-signed.pdf",
                "signature_valid": True,
            }]),
            "agreement_signature_valid": "Tak",
        },
        operation_token="lease-token",
        audit_log_service=AuditLogService(object()),
    )
    db.commit()

    training = db.query(SubmissionTraining).filter_by(submission_id=submission.id).one()
    assert training.is_locked is True
    assert training.agreement_file_id == signed_file.id
    assert json.loads(submission.training_agreements)[0]["signature_valid"] is True
    assert submission.data_json["_audit_pending"] == marker
    assert [item["event_type"] for item in marker["events"]] == [
        "SIGNED_DOCUMENT_UPLOADED",
        "SIGNATURE_VERIFIED",
    ]
    assert len({item["event_id"] for item in marker["events"]}) == 2
    assert submission.document_states["document_operation"] == ""
    assert db.query(SubmissionWorkflowEvent).filter_by(
        source="agreement_uploaded_by_beneficiary"
    ).count() == 1


def test_training_lock_rolls_back_together_with_required_audit_marker(db):
    service, submission, signed_file = _prepare_required_audit_lock(db)

    service.lock_for_agreement_with_required_audit(
        db,
        submission,
        "agreement-python",
        agreement_file=signed_file,
        verification={"result": "VALID_SIGNATURE"},
        submission_updates={"agreement_signature_valid": "Tak"},
        operation_token="lease-token",
        audit_log_service=AuditLogService(object()),
    )
    db.rollback()
    db.expire_all()

    restored = db.get(FormSubmission, submission.id)
    training = db.query(SubmissionTraining).filter_by(submission_id=restored.id).one()
    assert training.is_locked is False
    assert restored.agreement_signature_valid != "Tak"
    assert "_audit_pending" not in (restored.data_json or {})
    assert restored.document_states["document_operation"] == "lease-token"
    assert db.query(SubmissionWorkflowEvent).filter_by(
        source="agreement_uploaded_by_beneficiary"
    ).count() == 0


def test_public_template_uses_one_bulk_uploader_even_for_single_training():
    template = (Path(__file__).resolve().parents[1] / "templates" / "documents_to_sign.html").read_text(encoding="utf-8")
    documents = (Path(__file__).resolve().parents[1] / "templates" / "_participant_document_list.html").read_text(encoding="utf-8")
    upload = (Path(__file__).resolve().parents[1] / "templates" / "_training_agreements_overview.html").read_text(encoding="utf-8")

    assert template.count('include "_participant_document_list.html"') == 1
    assert documents.count('include "_training_agreements_overview.html"') == 1
    assert upload.count("data-bulk-agreement-upload") == 1
    assert "signed_agreement_pdf_{{ loop.index }}" not in upload


def test_locked_training_uses_associated_signed_file_when_legacy_json_is_stale(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python"])
    submission.training_agreements = json.dumps([
        {"id": "agreement-python", "training_id": "python", "filename": "python.pdf", "signature_valid": False}
    ])
    signed_file = SubmissionFile(
        submission_id=submission.id,
        public_submission_id=submission.submission_id,
        form_slug=submission.form_slug,
        document_id="training_agreement",
        document_type="signed_training_agreement",
        file_role="participant_signed",
        storage_provider="local",
        filename="python-signed.pdf",
        storage_path="output/sample/python-signed.pdf",
        signed=True,
    )
    db.add(signed_file)
    db.flush()

    assert service.lock_for_agreement(db, submission, "agreement-python", agreement_file_id=signed_file.id) is True
    summary = service.summary(db, submission, FIELD)

    assert summary["items"][0]["signed_agreement_filename"] == "python-signed.pdf"
    assert summary["items"][0]["is_locked"] is True


def test_generated_agreement_is_associated_with_one_training(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python", "excel"])

    service.associate_generated_agreements(
        db,
        submission,
        [{"id": "python", "training_id": "python", "filename": "python.pdf"}],
    )

    rows = {row.training_id: row for row in db.query(SubmissionTraining).all()}
    assert rows["python"].agreement_id == "python"
    assert rows["python"].status == "agreement_generated"
    assert rows["excel"].agreement_id == ""
    assert rows["excel"].status == "selected"


def test_downloaded_agreement_moves_only_its_training_to_upload_stage_without_locking(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python", "excel"])
    service.associate_generated_agreements(
        db,
        submission,
        [
            {"id": "agreement-python", "training_id": "python", "filename": "python.pdf"},
            {"id": "agreement-excel", "training_id": "excel", "filename": "excel.pdf"},
        ],
    )

    assert service.mark_agreement_downloaded(db, submission, "agreement-python", filename="python.pdf") is True
    assert service.mark_agreement_downloaded(db, submission, "agreement-python", filename="python.pdf") is False

    rows = {row.training_id: row for row in db.query(SubmissionTraining).all()}
    assert rows["python"].status == "agreement_waiting_for_beneficiary_signature"
    assert rows["python"].agreement_downloaded_at is not None
    assert rows["python"].is_locked is False
    assert rows["excel"].status == "agreement_generated"
    assert submission.process_status == "AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE"
    assert submission.workflow_step != submission.process_status
    assert db.query(SubmissionWorkflowEvent).filter_by(source="agreement_downloaded_by_beneficiary").count() == 1


def test_selection_and_generated_or_downloaded_agreements_do_not_use_locked_limit(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python"])
    row = db.query(SubmissionTraining).one()
    assert service.summary(db, submission, FIELD)["limit_used"] == 0

    service.associate_generated_agreements(db, submission, [{"id": "python", "training_id": "python"}])
    service.mark_agreement_downloaded(db, submission, "python")
    summary = service.summary(db, submission, FIELD)

    assert row.is_locked is False
    assert summary["limit_used"] == 0
    assert summary["limit_pending"] == 3000


def test_upload_rejects_lock_when_training_capacity_is_exhausted(db):
    field = {**FIELD, "catalog": [{**FIELD["catalog"][0], "capacity": 1}]}
    service = SubmissionTrainingService()
    first = make_submission(db)
    first.submission_id = "first"
    second = make_submission(db)
    second.submission_id = "second"
    for submission, agreement_id in ((first, "first-python"), (second, "second-python")):
        service.save(db, submission, field, ["python"])
        submission.training_agreements = json.dumps([
            {"id": agreement_id, "training": {"id": "python", "name": "Python", "price": "3000", "capacity": 1}}
        ])

    assert service.lock_for_agreement(db, first, "first-python") is True
    with pytest.raises(TrainingSelectionError, match="Brak dostępnych miejsc"):
        service.lock_for_agreement(db, second, "second-python")

    second_row = db.query(SubmissionTraining).filter_by(submission_id=second.id).one()
    assert second_row.is_locked is False


def test_legacy_signed_agreement_is_backfilled_as_locked(db):
    submission = make_submission(db)
    submission.selected_trainings = json.dumps(
        [{"id": "python", "name": "Python", "price": "3000"}]
    )
    submission.training_agreements = json.dumps(
        [{"id": "python", "training_id": "python", "signature_valid": True}]
    )

    summary = SubmissionTrainingService().summary(db, submission, FIELD)

    assert summary["items"][0]["is_locked"] is True
    row = db.query(SubmissionTraining).one()
    assert row.locked_by_event == "legacy_signed_agreement"


def test_existing_selected_normalized_row_is_backfilled_when_legacy_agreement_is_signed(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python"])
    submission.training_agreements = json.dumps([
        {"id": "python", "training_id": "python", "signature_valid": True}
    ])

    service.synchronize_legacy(db, submission)

    row = db.query(SubmissionTraining).one()
    assert row.is_locked is True
    assert row.status == "agreement_uploaded_by_beneficiary"
    assert row.locked_by_event == "legacy_signed_agreement"


def test_selection_view_contains_full_catalog_status_and_place_counts(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python"])

    view = service.selection_view(
        db,
        submission,
        FIELD,
        {
            "python": {
                "occupied_seats": 2,
                "available_seats": 8,
                "is_available": True,
            }
        },
    )

    python = next(item for item in view["catalog"] if item["id"] == "python")
    excel = next(item for item in view["catalog"] if item["id"] == "excel")
    assert python["participant_status_label"] == "Wybrane"
    assert python["display_occupied_seats"] == 2
    assert excel["participant_status_label"] == "Dostępne"


def test_locked_inactive_training_remains_visible_as_history(db):
    submission = make_submission(db)
    db.add(
        SubmissionTraining(
            submission_id=submission.id,
            training_id="inactive",
            training_name_snapshot="Nieaktywne",
            training_price_snapshot="100.00",
            status="agreement_uploaded_by_beneficiary",
            is_locked=True,
        )
    )
    db.flush()

    view = SubmissionTrainingService().selection_view(
        db,
        submission,
        FIELD,
        {},
    )

    assert all(item["id"] != "inactive" for item in view["catalog"])
    historical = next(item for item in view["historical_trainings"] if item["id"] == "inactive")
    assert historical["active"] is False
    assert historical["is_selected"] is False
    assert historical["is_locked"] is True
    assert historical["selection_preserved"] is True
    assert historical["participant_status_label"] == "Podpisana umowa wgrana"
    assert [item["id"] for item in view["historical_trainings"]] == ["inactive"]
    assert all(item["id"] != "inactive" for item in view["available_trainings"] + view["contracted_trainings"])


def test_cancelled_and_removed_snapshots_do_not_repopulate_active_catalog(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python"])
    row = db.query(SubmissionTraining).one()
    row.status = "cancelled"
    db.add(SubmissionFile(
        submission_id=submission.id, public_submission_id=submission.submission_id,
        form_slug=submission.form_slug, document_type="training_agreement",
        training_key="python", filename="old.pdf", storage_path="archive/old.pdf",
        status="cancelled", signed=True,
    ))
    db.flush()

    view = service.selection_view(db, submission, FIELD)
    assert next(item for item in view["available_trainings"] if item["id"] == "python")["is_selected"] is False
    history = next(item for item in view["historical_trainings"] if item["id"] == "python")
    assert history["status"] == "cancelled"
    assert history["agreement_status_label"] == "Umowa unieważniona"

    row.status = "removed"
    field_without_python = {**FIELD, "catalog": [item for item in FIELD["catalog"] if item["id"] != "python"]}
    view = service.selection_view(db, submission, field_without_python)
    assert all(item["id"] != "python" for item in view["catalog"] + view["available_trainings"])
    removed_history = next(item for item in view["historical_trainings"] if item["id"] == "python")
    assert removed_history["status"] == "removed"
    assert removed_history["agreement_status_label"] == "Umowa unieważniona"
    with pytest.raises(TrainingSelectionError, match="nie jest już dostępne"):
        service.save(db, submission, field_without_python, ["python"])


def test_historical_contract_counts_towards_limit_without_blocking_new_group(db):
    submission = make_submission(db)
    field = {**FIELD, "catalog": [
        {**training, "selection_group": "shared" if training["id"] in {"python", "inactive"} else ""}
        for training in FIELD["catalog"]
    ]}
    db.add(SubmissionTraining(
        submission_id=submission.id, training_id="inactive",
        training_name_snapshot="Nieaktywne", training_price_snapshot="100.00",
        status="agreement_signed_by_office", is_locked=True,
    ))
    db.flush()

    service = SubmissionTrainingService()
    summary = service.save(db, submission, field, ["python"], {
        "inactive": {"available_seats": 0}, "python": {"available_seats": 1},
    })
    view = service.selection_view(db, submission, field)

    assert summary["limit_used"] == 100
    assert summary["limit_pending"] == 3000
    assert summary["limit_remaining_after_selection"] == 1900
    assert [item["id"] for item in view["historical_trainings"]] == ["inactive"]
    assert [item["id"] for item in view["available_trainings"]] == ["python", "excel"]


def test_selection_snapshot_is_not_changed_by_later_catalog_edits(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    original_field = {
        "name": "selected_trainings",
        "currency": "PLN",
        "max_total_amount": "5000",
        "catalog": [
            {
                "id": "stable-id",
                "name": "Excel — edycja wiosenna",
                "description": "Opis zapisany w chwili wyboru.",
                "price": "1200.00",
                "currency": "PLN",
                "active": True,
                "version": 2,
                "dates": [
                    {
                        "start_date": "2026-09-10",
                        "start_time": "09:00",
                        "end_time": "15:00",
                        "location": "Poznań",
                    }
                ],
            }
        ],
    }

    service.save(db, submission, original_field, ["stable-id"])
    row = db.query(SubmissionTraining).one()

    assert row.training_snapshot["name"] == "Excel — edycja wiosenna"
    assert row.training_snapshot["price"] == "1200.00"
    assert row.training_snapshot["version"] == 2
    assert row.training_snapshot["location"] == "Poznań"
    assert row.training_snapshot["dates"][0]["start_date"] == "2026-09-10"

    changed_field = {
        **original_field,
        "catalog": [
            {
                **original_field["catalog"][0],
                "name": "Excel — nowa edycja",
                "description": "Nowy opis katalogowy.",
                "price": "1800.00",
                "version": 3,
                "dates": [
                    {
                        "start_date": "2027-01-15",
                        "location": "Warszawa",
                    }
                ],
            }
        ],
    }
    summary = service.summary(db, submission, changed_field)
    stored_selection = json.loads(submission.selected_trainings)[0]

    assert summary["items"][0]["name"] == "Excel — edycja wiosenna"
    assert summary["items"][0]["price"] == "1200.00"
    assert summary["items"][0]["description"] == "Opis zapisany w chwili wyboru."
    assert summary["items"][0]["version"] == 2
    assert summary["items"][0]["location"] == "Poznań"
    assert stored_selection["name"] == "Excel — edycja wiosenna"
    assert stored_selection["price"] == "1200.00"


def test_archived_locked_training_remains_in_limit_without_catalog_record(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python"])
    row = db.query(SubmissionTraining).one()
    row.is_locked = True
    row.status = "agreement_signed_by_office"

    field_without_archived_training = {
        **FIELD,
        "catalog": [
            training
            for training in FIELD["catalog"]
            if training["id"] != "python"
        ],
    }
    summary = service.summary(db, submission, field_without_archived_training)

    assert summary["limit_used"] == 3000
    assert summary["limit_pending"] == 0
    assert summary["limit_locked"] == 3000
    assert summary["items"][0]["id"] == "python"
    assert summary["items"][0]["name"] == "Python"


def test_previously_selected_archived_training_is_preserved_on_save(db):
    submission = make_submission(db)
    service = SubmissionTrainingService()
    service.save(db, submission, FIELD, ["python"])
    archived_field = {
        **FIELD,
        "catalog": [
            training
            for training in FIELD["catalog"]
            if training["id"] != "python"
        ],
    }

    summary = service.save(db, submission, archived_field, ["python"])
    row = db.query(SubmissionTraining).one()

    assert row.status == "selected"
    assert summary["limit_used"] == 0
    assert summary["limit_pending"] == 3000
    assert summary["items"][0]["id"] == "python"
    assert json.loads(submission.selected_trainings)[0]["id"] == "python"
