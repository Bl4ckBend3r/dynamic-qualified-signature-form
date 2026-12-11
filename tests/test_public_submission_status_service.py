import json

import pytest

from services.public_submission_status_service import build_public_submission_status


def accepted_row(**updates):
    row = {
        "officer_decision": "TAK",
        "acceptance_required": "TAK",
        "declaration_required": "Tak",
        "agreement_required": "Tak",
        "declaration_generated": "",
        "declaration_filename": "",
        "declaration_signature_valid": "",
        "agreement_blocked": "",
        "agreement_block_reason": "",
        "agreement_generated": "",
        "agreement_filename": "",
        "agreement_signature_valid": "",
    }
    row.update(updates)
    return row


def test_old_signed_agreement_does_not_set_new_selection_status():
    status = build_public_submission_status(accepted_row(
        process_status="AGREEMENT_SIGNED_BY_OFFICE",
        declaration_signature_valid="Tak",
        selected_trainings=json.dumps([{"id": "python", "name": "Python"}]),
        training_agreements=json.dumps([{"id": "python", "training_id": "python",
                                         "filename": "old.pdf", "signature_valid": True,
                                         "participant_status": "removed"}]),
        agreement_generated="Tak", agreement_filename="old.pdf",
        agreement_signature_valid="Tak",
    ))
    assert status["agreement_status"] == "Oczekuje na wygenerowanie umowy"
    assert status["agreement_completed"] is False


def test_removed_last_training_does_not_expose_old_signed_agreement_as_current():
    status = build_public_submission_status(accepted_row(
        process_status="AGREEMENT_SIGNED_BY_OFFICE",
        declaration_signature_valid="Tak", selected_trainings="[]",
        training_agreements=json.dumps([{"id": "python", "filename": "old.pdf",
                                         "signature_valid": True}]),
        agreement_generated="Tak", agreement_filename="old.pdf",
        agreement_signature_valid="Tak",
    ))
    assert status["agreement_status"] == "Oczekuje na wybór szkolenia"
    assert status["can_download_agreement"] is False
    assert status["agreement_completed"] is False


def test_explicit_agreement_step_does_not_offer_old_document_after_cancellation():
    config = {
        "documents": [{"id": "declaration", "fields": [{
            "type": "training_selection", "name": "selected_trainings",
            "catalog": [{"id": "python", "name": "Python", "price": "100"}],
        }]}],
        "workflow": {"flow_mode": "explicit", "steps": [{
            "id": "agreement", "stage_type": "user_action", "type": "generate_document",
            "document_id": "agreement", "action": "await_signature",
            "status": "AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE",
        }]},
    }
    status = build_public_submission_status(accepted_row(
        process_status="AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE",
        workflow_step="agreement", selected_trainings="[]",
        training_agreements=json.dumps([{"id": "python", "filename": "old.pdf"}]),
        agreement_filename="old.pdf",
    ), form_config=config)
    assert status["agreement_status"] == "Oczekuje na wybór szkolenia"
    assert status["can_generate_agreement"] is False
    assert status["can_download_agreement"] is False
    assert status["can_upload_signed_agreement"] is False


@pytest.mark.parametrize(
    ("row", "title", "next_action"),
    [
        (
            accepted_row(
                process_status="DECLARATION_WAITING_FOR_SIGNATURE",
                declaration_generated="Tak",
                declaration_filename="deklaracja.pdf",
            ),
            "Deklaracja jest gotowa do podpisania",
            "Podpisz i wgraj deklarację.",
        ),
        (
            accepted_row(
                process_status="AGREEMENT_READY",
                declaration_signature_valid="Tak",
            ),
            "Umowa jest gotowa do wygenerowania",
            "Wygeneruj umowę.",
        ),
        (
            accepted_row(
                process_status="AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE",
                declaration_signature_valid="Tak",
                agreement_generated="Tak",
                agreement_filename="umowa.pdf",
            ),
            "Umowa jest gotowa do podpisania",
            "Pobierz umowę, podpisz ją i wgraj podpisany plik w sekcji „Wgraj podpisane umowy”.",
        ),
        (
            accepted_row(
                process_status="AGREEMENT_UPLOADED_BY_BENEFICIARY",
                declaration_signature_valid="Tak",
                agreement_generated="Tak",
                agreement_filename="umowa.pdf",
                agreement_signature_valid="Tak",
            ),
            "Umowa oczekuje na podpis urzędu",
            "Poczekaj na podpis i potwierdzenie urzędu.",
        ),
        (
            accepted_row(
                process_status="AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE",
                declaration_signature_valid="Tak",
                agreement_generated="Tak",
                agreement_filename="umowa.pdf",
                agreement_signature_valid="Tak",
            ),
            "Umowa oczekuje na podpis urzędu",
            "Poczekaj na podpis i potwierdzenie urzędu.",
        ),
        (
            accepted_row(
                process_status="PROCESS_COMPLETED",
                declaration_signature_valid="Tak",
                agreement_generated="Tak",
                agreement_filename="umowa.pdf",
                agreement_signature_valid="Tak",
            ),
            "Proces został zakończony",
            "Nie musisz wykonywać kolejnych czynności.",
        ),
    ],
)
def test_public_status_scenarios_are_consistent(row, title, next_action):
    status = build_public_submission_status(row)

    assert status["status_title"] == title
    assert status["next_action"] == next_action


def test_blocked_agreement_overrides_stale_positive_status_and_disables_actions():
    status = build_public_submission_status(
        accepted_row(
            process_status="AGREEMENT_READY",
            declaration_signature_valid="Tak",
            agreement_blocked="Tak",
            agreement_block_reason="Warunki deklaracji nie zostały spełnione.",
            agreement_generated="Tak",
            agreement_filename="umowa.pdf",
        )
    )

    assert status["effective_process_status"] == "AGREEMENT_BLOCKED"
    assert status["status_title"] == "Umowa nie może zostać wygenerowana"
    assert status["status_description"] == (
        "Deklaracja została zweryfikowana, ale warunki wymagane do wygenerowania umowy nie zostały spełnione."
    )
    assert status["application_status"] == "Wniosek zaakceptowany przez urzędnika"
    assert status["declaration_status"] == "Etap zakończony poprawnie"
    assert status["agreement_status"] == "Umowa zablokowana"
    assert status["blocking_reason"] == "Warunki deklaracji nie zostały spełnione."
    assert status["can_generate_agreement"] is False
    assert status["can_download_agreement"] is False
    assert status["can_upload_signed_agreement"] is False
    assert "podpis" not in status["next_action"].lower()


def test_pdf_generation_failure_overrides_explicit_workflow_and_disables_document_actions():
    row = accepted_row(
        process_status="PDF_GENERATION_FAILED",
        workflow_step="documents",
        workflow_stage="documents",
        declaration_filename="declaration.pdf",
        agreement_filename="agreement.pdf",
    )
    form_config = {
        "workflow": {
            "flow_mode": "explicit",
            "initial_step": "documents",
            "steps": [{
                "id": "documents",
                "stage_type": "documents",
                "document_lifecycle": "group",
                "status": "WAITING_FOR_SIGNATURE",
                "user_label": "Podpisz dokument",
            }],
        },
        "documents": [{
            "id": "declaration",
            "kind": "generated_pdf",
            "workflow_step": "documents",
            "signature_required": True,
        }],
    }

    status = build_public_submission_status(row, form_config=form_config)

    assert status["effective_process_status"] == "PDF_GENERATION_FAILED"
    assert status["status_title"] == "Zgłoszenie zostało zapisane"
    assert status["status"]["step"] == "documents"
    assert status["can_fill_declaration"] is False
    assert status["can_download_declaration"] is False
    assert status["can_upload_signed_declaration"] is False
    assert status["can_generate_agreement"] is False
    assert status["can_download_agreement"] is False
    assert status["can_upload_signed_agreement"] is False


def test_pdf_continuation_pending_remains_publicly_blocked_after_status_restore():
    row = accepted_row(
        process_status="FORM_SUBMITTED",
        workflow_step="submission",
        workflow_stage="submission",
        data_json={
            "_pdf_generation_retry": {
                "phase": "continuation_pending",
                "pdf_filename": "sample.pdf",
            }
        },
    )

    status = build_public_submission_status(row)

    assert status["effective_process_status"] == "PDF_GENERATION_FAILED"
    assert status["can_download_declaration"] is False
    assert status["can_upload_signed_declaration"] is False
    assert status["can_upload_signed_agreement"] is False


def test_training_agreement_upload_is_available_only_after_download():
    agreement = {
        "id": "python",
        "filename": "python.pdf",
        "signature_valid": False,
        "participant_status": "agreement_generated",
        "agreement_downloaded": False,
    }
    row = accepted_row(
        process_status="AGREEMENT_READY",
        declaration_signature_valid="Tak",
        agreement_generated="Tak",
        agreement_filename="python.pdf",
        training_agreements=json.dumps([agreement]),
    )
    assert build_public_submission_status(row)["can_upload_signed_agreement"] is False

    agreement.update(participant_status="agreement_waiting_for_beneficiary_signature", agreement_downloaded=True)
    row["training_agreements"] = json.dumps([agreement])
    row["process_status"] = "AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE"
    assert build_public_submission_status(row)["can_upload_signed_agreement"] is True


def test_public_presenter_exposes_only_one_current_status_message():
    status = build_public_submission_status(
        accepted_row(
            process_status="AGREEMENT_BLOCKED",
            declaration_signature_valid="Tak",
            agreement_blocked="Tak",
            agreement_block_reason="Brak spełnionych warunków.",
        )
    )
    messages = status["status_messages"]

    assert messages == [{"type": "current", "text": "Umowa nie może zostać wygenerowana"}]
    assert status["status"]["title"] == "Umowa nie może zostać wygenerowana"
    assert status["status"]["reason"] == "Brak spełnionych warunków."


@pytest.mark.parametrize(
    ("row", "expected_title", "expected_step"),
    [
        (
            accepted_row(
                workflow_step="agreement_signature",
                process_status="OFFICER_ACCEPTED",
                declaration_signature_valid="Tak",
                agreement_generated="Tak",
                agreement_filename="umowa.pdf",
            ),
            "Umowa jest gotowa do podpisania",
            "agreement_signature",
        ),
        (
            {
                "workflow_step": "officer_review",
                "process_status": "FORM_SUBMITTED",
                "officer_decision": "",
                "acceptance_required": "",
            },
            "Wniosek oczekuje na decyzję",
            "officer_review",
        ),
        (
            accepted_row(
                workflow_step="declaration_signature",
                process_status="OFFICER_ACCEPTED",
                declaration_generated="Tak",
                declaration_filename="deklaracja.pdf",
            ),
            "Deklaracja jest gotowa do podpisania",
            "declaration_signature",
        ),
        (
            accepted_row(
                workflow_step="waiting_for_correction",
                process_status="OFFICER_ACCEPTED",
                correction_message="Popraw dane kontaktowe.",
            ),
            "Wniosek wymaga poprawy",
            "waiting_for_correction",
        ),
        (
            {
                "workflow_step": "end_rejected",
                "process_status": "FORM_SUBMITTED",
                "officer_decision": "NIE",
                "officer_decision_reason": "Brak wymaganych danych.",
            },
            "Wniosek został odrzucony",
            "end_rejected",
        ),
        (
            accepted_row(
                workflow_step="completed",
                process_status="OFFICER_ACCEPTED",
                declaration_signature_valid="Tak",
                agreement_signature_valid="Tak",
            ),
            "Proces został zakończony",
            "completed",
        ),
    ],
)
def test_current_workflow_step_selects_exactly_one_public_status(row, expected_title, expected_step):
    status = build_public_submission_status(row)

    assert status["status"]["title"] == expected_title
    assert status["status"]["step"] == expected_step
    assert status["status_title"] == expected_title
    assert len(status["status_messages"]) == 1


def test_legacy_submission_without_workflow_step_uses_existing_process_fallback():
    status = build_public_submission_status(
        accepted_row(
            process_status="AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE",
            declaration_signature_valid="Tak",
            agreement_generated="Tak",
            agreement_filename="legacy-umowa.pdf",
        ),
        current_step="submission",
    )

    assert status["status"]["title"] == "Umowa jest gotowa do podpisania"
    assert status["status"]["step"] == "AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE"


@pytest.mark.parametrize(
    ("workflow_step", "workflow_stage", "document_enabled", "expected"),
    [
        ("declaration", "officer_review", True, True),
        ("officer_review", "declaration", True, False),
        ("declaration", "officer_review", False, False),
    ],
)
def test_explicit_declaration_availability_uses_current_step_and_versioned_document(
    workflow_step, workflow_stage, document_enabled, expected,
):
    config = {
        "documents": [{"id": "declaration", "enabled": document_enabled}],
        "workflow": {"flow_mode": "explicit", "steps": [
            {"id": "officer_review", "stage_type": "decision", "status": "WAITING_FOR_OFFICER_DECISION"},
            {"id": "declaration", "stage_type": "user_action", "document_id": "declaration",
             "action": "generate_document", "status": "DECLARATION_READY",
             "next_action": "Uzupełnij i wygeneruj deklarację"},
        ]},
    }
    status = build_public_submission_status(
        accepted_row(process_status="DECLARATION_READY", workflow_step=workflow_step,
                     workflow_stage=workflow_stage),
        form_config=config,
    )

    assert status["can_fill_declaration"] is expected
    if expected:
        assert status["status_title"] == "Deklaracja gotowa"
        assert status["next_action"] == "Uzupełnij i wygeneruj deklarację"
