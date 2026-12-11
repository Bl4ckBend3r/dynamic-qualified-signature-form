from __future__ import annotations

import json
from typing import Any, Mapping

from services.process_service import (
    OfficerDecision,
    ProcessStatus,
    build_process_state,
    get_officer_decision,
    is_agreement_required,
    is_agreement_signature_valid,
    is_declaration_required,
    is_declaration_signature_valid,
    is_yes,
    has_pending_pdf_generation,
)
from services.status_catalog import WORKFLOW_STATUS_LABELS, get_status_label
from services.workflow_config_service import (
    DEFAULT_STEP_STATUS,
    DOCUMENTS_STAGE_TYPE,
    workflow_stage_type,
)
from services.workflow_service import workflow_document_action, workflow_step_document_id


REJECTED_STATUSES = {
    ProcessStatus.AUTO_REJECTED,
    ProcessStatus.OFFICER_REJECTED,
    ProcessStatus.PARTICIPANT_REJECTED,
}


def build_readonly_submission_status(row: Mapping[str, Any], *, form_config: Mapping[str, Any] | None = None) -> dict[str, str]:
    """Explicit public allowlist: no actions, identifiers, reasons or participant data."""
    status = build_public_submission_status(row, form_config=form_config)
    return {"status_label": status["status_title"]}
CORRECTION_STATUSES = {
    ProcessStatus.RETURNED_FOR_CORRECTION,
    ProcessStatus.AGREEMENT_REJECTED_BY_OFFICE,
    ProcessStatus.BENEFICIARY_AGREEMENT_REJECTED,
}
DECLARATION_COMPLETED_STATUSES = {
    ProcessStatus.DECLARATION_SIGNED,
    ProcessStatus.AGREEMENT_BLOCKED,
    ProcessStatus.AGREEMENT_READY,
    ProcessStatus.AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE,
    ProcessStatus.AGREEMENT_UPLOADED_BY_BENEFICIARY,
    ProcessStatus.AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE,
    ProcessStatus.AGREEMENT_SIGNED_BY_OFFICE,
    ProcessStatus.AGREEMENT_WAITING_FOR_SIGNATURE,
    ProcessStatus.AGREEMENT_UPLOADED,
    ProcessStatus.AGREEMENT_SIGNED,
    ProcessStatus.PROCESS_COMPLETED,
    ProcessStatus.PARTICIPANT_ACCEPTED,
}
AGREEMENT_WAITING_FOR_OFFICE_STATUSES = {
    ProcessStatus.AGREEMENT_UPLOADED_BY_BENEFICIARY,
    ProcessStatus.AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE,
    ProcessStatus.AGREEMENT_UPLOADED,
}
COMPLETED_STATUSES = {
    ProcessStatus.AGREEMENT_SIGNED_BY_OFFICE,
    ProcessStatus.AGREEMENT_SIGNED,
    ProcessStatus.BENEFICIARY_AGREEMENT_CONFIRMED,
    ProcessStatus.PROCESS_COMPLETED,
    ProcessStatus.PARTICIPANT_ACCEPTED,
}
ACCEPTED_STATUSES = {
    ProcessStatus.OFFICER_ACCEPTED,
    ProcessStatus.ACCEPTED_WAITING_FOR_ADDITIONAL_FIELDS,
    ProcessStatus.ADDITIONAL_FIELDS_COMPLETED,
    ProcessStatus.DECLARATION_NOT_REQUIRED,
    ProcessStatus.DECLARATION_READY,
    ProcessStatus.DECLARATION_WAITING_FOR_SIGNATURE,
    ProcessStatus.DECLARATION_SIGNED,
    ProcessStatus.DECLARATION_SIGNATURE_INVALID,
    ProcessStatus.TRAINING_SELECTION_OPEN,
    ProcessStatus.AGREEMENT_NOT_REQUIRED,
    ProcessStatus.AGREEMENT_BLOCKED,
    ProcessStatus.AGREEMENT_READY,
    ProcessStatus.AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE,
    ProcessStatus.AGREEMENT_UPLOADED_BY_BENEFICIARY,
    ProcessStatus.AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE,
    ProcessStatus.AGREEMENT_SIGNED_BY_OFFICE,
    ProcessStatus.AGREEMENT_REJECTED_BY_OFFICE,
    ProcessStatus.AGREEMENT_WAITING_FOR_SIGNATURE,
    ProcessStatus.AGREEMENT_UPLOADED,
    ProcessStatus.BENEFICIARY_AGREEMENT_CONFIRMED,
    ProcessStatus.BENEFICIARY_AGREEMENT_REJECTED,
    ProcessStatus.AGREEMENT_SIGNED,
    ProcessStatus.AGREEMENT_SIGNATURE_INVALID,
    ProcessStatus.PARTICIPANT_ACCEPTED,
    ProcessStatus.PROCESS_COMPLETED,
}


def build_public_submission_status(
    row: Mapping[str, Any],
    *,
    form_config: Mapping[str, Any] | None = None,
    current_step: str | None = None,
) -> dict[str, Any]:
    state = build_process_state(row)
    workflow_context = _workflow_context(row, form_config=form_config, current_step=current_step)
    pdf_generation_failed = has_pending_pdf_generation(row)
    status = (
        ProcessStatus.PDF_GENERATION_FAILED
        if pdf_generation_failed
        else (_status_for_workflow_context(workflow_context) or state.status)
    )
    decision = get_officer_decision(row)
    rejected = status in REJECTED_STATUSES or decision == OfficerDecision.REJECTED
    correction = status in CORRECTION_STATUSES
    blocked = state.agreement_blocked or status == ProcessStatus.AGREEMENT_BLOCKED
    accepted = decision == OfficerDecision.ACCEPTED or status in ACCEPTED_STATUSES
    declaration_required = is_declaration_required(row)
    configured_step = workflow_context.get("config") or {}
    explicit_flow = (form_config or {}).get("workflow", {}).get("flow_mode") == "explicit"
    documents = (form_config or {}).get("documents") or []
    declaration_enabled = any(
        document.get("id") == "declaration" and document.get("enabled", True)
        for document in documents if isinstance(document, Mapping)
    )
    from services.documents.document_workflow_service import (
        document_step_state, group_document_policy, step_documents, uses_document_group,
    )
    active_documents = {item["id"]: item for item in step_documents(form_config or {}, configured_step)} if explicit_flow else {}
    if "declaration" in active_documents:
        declaration_required = True
    elif explicit_flow and workflow_document_action(configured_step, "declaration") and declaration_enabled:
        declaration_required = True
    agreement_required = is_agreement_required(row)
    explicit_status = str(row.get("process_status") or "").strip()
    declaration_completed = is_declaration_signature_valid(row) or (
        bool(explicit_status) and status in DECLARATION_COMPLETED_STATUSES
    )
    training_agreements = _active_training_agreements(row)
    selected_trainings = _training_agreements(row.get("selected_trainings"))
    has_training_selection = bool(str(row.get("selected_trainings") or "").strip())
    has_active_agreement_selection = bool(selected_trainings) or not has_training_selection
    generated_training_ids = {
        str(item.get("training_id") or item.get("id") or "").strip()
        for item in training_agreements if str(item.get("filename") or "").strip()
    }
    awaiting_generation = agreement_required and any(
        str(item.get("id") or item.get("training_id") or "").strip()
        and str(item.get("id") or item.get("training_id") or "").strip() not in generated_training_ids
        for item in selected_trainings
    )
    pending_training_agreements = [
        item for item in training_agreements
        if item.get("filename") and not bool(item.get("signature_valid"))
    ]
    normalized_training_states = any("participant_status" in item for item in training_agreements)
    uploadable_training_agreements = [
        item for item in pending_training_agreements
        if not normalized_training_states
        or bool(item.get("agreement_downloaded"))
        or str(item.get("participant_status") or "") in {
            "agreement_downloaded", "agreement_waiting_for_beneficiary_signature"
        }
    ]
    agreement_completed = has_active_agreement_selection and status in COMPLETED_STATUSES and not pending_training_agreements and not awaiting_generation
    beneficiary_signed = (
        is_agreement_signature_valid(row) or status in AGREEMENT_WAITING_FOR_OFFICE_STATUSES
    ) and has_active_agreement_selection and not pending_training_agreements and not awaiting_generation

    application_status = _application_status(status, decision)
    declaration_status = _declaration_status(
        row,
        accepted=accepted,
        required=declaration_required,
        completed=declaration_completed,
    )
    agreement_status = _agreement_status(
        row,
        status=status,
        required=agreement_required,
        blocked=blocked,
        completed=agreement_completed,
        beneficiary_signed=beneficiary_signed,
        can_generate=state.can_generate_agreement,
        awaiting_generation=awaiting_generation,
        has_active_selection=has_active_agreement_selection,
    )

    headline, description, next_action, variant = _primary_message(
        status=status,
        rejected=rejected,
        correction=correction,
        blocked=blocked,
        accepted=accepted,
        declaration_required=declaration_required,
        declaration_completed=declaration_completed,
        agreement_required=agreement_required,
        agreement_completed=agreement_completed,
        beneficiary_signed=beneficiary_signed,
        declaration_generated=is_yes(row.get("declaration_generated")),
        agreement_generated=is_yes(row.get("agreement_generated")),
    )
    if awaiting_generation and agreement_required and declaration_completed:
        headline = "Umowa do wygenerowania"
        description = "Wygeneruj brakujące umowy dla nowych szkoleń."
        next_action = "Wygeneruj brakujące umowy."
        variant = "warning"
    if explicit_flow and configured_step and not pdf_generation_failed:
        step_status = str(configured_step.get("status") or "")
        headline = str(configured_step.get("user_label") or WORKFLOW_STATUS_LABELS.get(step_status) or headline).strip()
    elif not pdf_generation_failed and configured_step.get("user_label") and configured_step.get("type") == "manual_decision":
        headline = str(configured_step["user_label"]).strip()
    if not pdf_generation_failed:
        description = str(configured_step.get("description") or description).strip()
        next_action = str(configured_step.get("next_action") or next_action).strip()

    can_download_declaration = (
        not pdf_generation_failed
        and bool(row.get("declaration_filename"))
        and accepted
        and not declaration_completed
    )
    can_upload_signed_declaration = (
        can_download_declaration
        and not rejected
        and not correction
        and not is_declaration_signature_valid(row)
    )
    can_download_agreement = (
        not pdf_generation_failed
        and has_active_agreement_selection
        and
        bool(row.get("agreement_filename") or row.get("training_agreements"))
        and not blocked
        and not rejected
        and not correction
    )
    can_upload_signed_agreement = (
        can_download_agreement
        and (
            bool(uploadable_training_agreements)
            or (not training_agreements and not beneficiary_signed)
        )
        and not agreement_completed
    )
    can_fill_declaration = (
        accepted
        and declaration_required
        and not declaration_completed
        and not rejected
        and not correction
    )

    can_generate_agreement = bool(state.can_generate_agreement and has_active_agreement_selection and accepted and not rejected and not correction and not blocked)
    if explicit_flow and not pdf_generation_failed:
        if active_documents and uses_document_group(form_config or {}, configured_step):
            items = (document_step_state(row, str(configured_step.get("id") or "")).get("documents") or {})
            declaration_item = items.get("declaration") or {}
            declaration_document = active_documents.get("declaration")
            can_fill_declaration = bool(declaration_document and not declaration_item.get("data_confirmed") and
                                        not declaration_item.get("completed"))
            can_download_declaration = bool(declaration_item.get("generated_filename") or
                                            declaration_item.get("uploaded_filename"))
            can_upload_signed_declaration = bool(declaration_document and
                group_document_policy(configured_step, declaration_document)["upload_required"] and
                can_download_declaration and not declaration_item.get("completed"))
            agreement_document = active_documents.get("agreement") or active_documents.get("training_agreement")
            agreement_item = items.get(agreement_document["id"]) or {} if agreement_document else {}
            agreement_policy = group_document_policy(configured_step, agreement_document) if agreement_document else {}
            can_generate_agreement = bool(agreement_document and agreement_policy["generate"] and
                                          not agreement_item.get("generated_filename") and not agreement_item.get("completed"))
            can_download_agreement = bool(agreement_item.get("generated_filename") or agreement_item.get("uploaded_filename"))
            can_upload_signed_agreement = bool(agreement_document and agreement_policy["upload_required"] and
                                               can_download_agreement and not agreement_item.get("completed"))
        else:
            document_id = workflow_step_document_id(configured_step)
            action = workflow_document_action(configured_step, document_id)
            active_action = workflow_stage_type(configured_step) in {
                DOCUMENTS_STAGE_TYPE, "user_action", "system"
            } and not configured_step.get("final")
            declaration_stage = active_action and document_id == "declaration"
            agreement_stage = active_action and document_id in {"agreement", "training_agreement"}
            can_fill_declaration = bool(declaration_stage and declaration_enabled and action == "generate_document")
            can_download_declaration = bool(declaration_stage and row.get("declaration_filename"))
            can_upload_signed_declaration = bool(declaration_stage and action == "await_signature" and can_download_declaration and not is_declaration_signature_valid(row))
            can_generate_agreement = bool(agreement_stage and action == "generate_document")
            can_download_agreement = bool(agreement_stage and (row.get("agreement_filename") or row.get("training_agreements")))
            can_upload_signed_agreement = bool(agreement_stage and action == "await_signature" and can_download_agreement and not agreement_completed)
        application_status = headline
        description = str(configured_step.get("description") or "")
        next_action = str(configured_step.get("next_action") or ("Oczekuj na rozpatrzenie decyzji." if configured_step.get("stage_type") == "decision" else ""))

    blocking_reason = state.block_reason if blocked else ""
    from services.documents.document_workflow_service import is_document_step, document_step_status
    composite = not pdf_generation_failed and is_document_step(configured_step)
    if composite:
        document_status = document_step_status(row, configured_step)
        headline, description, variant = document_status["title"], document_status["message"], document_status["variant"]
        next_action = ""
        if not uses_document_group(form_config or {}, configured_step):
            can_fill_declaration = can_generate_agreement = can_download_declaration = can_download_agreement = False
            can_upload_signed_declaration = can_upload_signed_agreement = False
        blocked = False
        blocking_reason = ""
    if pdf_generation_failed:
        can_fill_declaration = can_generate_agreement = can_download_declaration = can_download_agreement = False
        can_upload_signed_declaration = can_upload_signed_agreement = False
    from services.training_catalog_service import TrainingCatalogService
    if TrainingCatalogService.get_training_field(form_config or {}) is not None and not has_active_agreement_selection:
        can_generate_agreement = can_download_agreement = can_upload_signed_agreement = False
    from services.instruction_html_service import sanitize_workflow_instruction_html

    description = sanitize_workflow_instruction_html(description)
    next_action = sanitize_workflow_instruction_html(next_action)
    status_reason = (
        blocking_reason
        or (str(row.get("correction_message") or "").strip() if correction else "")
        or (str(row.get("officer_decision_reason") or "").strip() if rejected else "")
    )
    current_status = {
        "variant": variant,
        "title": headline,
        "message": description,
        "next_action": next_action,
        "reason": status_reason,
        "step": workflow_context.get("id") or status.value,
    }
    return {
        "status": current_status,
        "composite_document": composite,
        "current_workflow_step": current_status["step"],
        "effective_process_status": (
            ProcessStatus.PDF_GENERATION_FAILED.value
            if pdf_generation_failed
            else state.status.value
        ),
        "process_status_label": get_status_label(
            ProcessStatus.PDF_GENERATION_FAILED.value
            if pdf_generation_failed
            else state.status.value
        ),
        "application_status": application_status,
        "declaration_status": declaration_status,
        "agreement_status": agreement_status,
        "blocking_reason": blocking_reason,
        "status_reason": status_reason,
        "next_action": next_action,
        "status_title": headline,
        "status_description": description,
        "status_variant": variant,
        "status_messages": [{"type": "current", "text": headline}],
        "declaration_completed": declaration_completed,
        "agreement_completed": agreement_completed,
        "agreement_blocked": blocked,
        "can_view_status_details": accepted or blocked,
        "can_fill_declaration": can_fill_declaration,
        "can_download_declaration": can_download_declaration,
        "can_upload_signed_declaration": can_upload_signed_declaration,
        "can_generate_agreement": can_generate_agreement,
        "can_download_agreement": can_download_agreement,
        "can_upload_signed_agreement": can_upload_signed_agreement,
    }


def _application_status(status: ProcessStatus, decision: OfficerDecision) -> str:
    if status == ProcessStatus.PDF_GENERATION_FAILED:
        return "Zgłoszenie zapisane — dokument oczekuje na przygotowanie"
    if status == ProcessStatus.AUTO_REJECTED:
        return "Wniosek odrzucony automatycznie"
    if decision == OfficerDecision.REJECTED or status in REJECTED_STATUSES:
        return "Wniosek odrzucony przez urzędnika"
    if status == ProcessStatus.RETURNED_FOR_CORRECTION:
        return "Wniosek wysłany do poprawy"
    if decision == OfficerDecision.ACCEPTED:
        return "Wniosek zaakceptowany przez urzędnika"
    return "Wniosek oczekuje na decyzję urzędnika"


def _declaration_status(row, *, accepted: bool, required: bool, completed: bool) -> str:
    if not required:
        return "Deklaracja niewymagana"
    if completed:
        return "Etap zakończony poprawnie"
    if is_yes(row.get("declaration_generated")) or row.get("declaration_filename"):
        return "Deklaracja gotowa do podpisania"
    if accepted:
        return "Deklaracja oczekuje na wypełnienie"
    return "Deklaracja jeszcze niedostępna"


def _agreement_status(
    row,
    *,
    status: ProcessStatus,
    required: bool,
    blocked: bool,
    completed: bool,
    beneficiary_signed: bool,
    can_generate: bool,
    awaiting_generation: bool = False,
    has_active_selection: bool = True,
) -> str:
    if blocked:
        return "Umowa zablokowana"
    if not required:
        return "Umowa niewymagana"
    if not has_active_selection:
        return "Oczekuje na wybór szkolenia"
    if completed:
        return "Umowa podpisana przez urząd"
    if beneficiary_signed:
        return "Oczekuje na podpis urzędu"
    if awaiting_generation:
        return "Oczekuje na wygenerowanie umowy"
    if is_yes(row.get("agreement_generated")) or row.get("agreement_filename"):
        return "Oczekuje na podpis uczestnika"
    if can_generate or status == ProcessStatus.AGREEMENT_READY:
        return "Oczekuje na wygenerowanie umowy"
    return "Umowa jeszcze niedostępna"


def _workflow_context(
    row: Mapping[str, Any],
    *,
    form_config: Mapping[str, Any] | None,
    current_step: str | None,
) -> dict[str, Any]:
    workflow = (form_config or {}).get("workflow") or {}
    persisted_step = str(row.get("workflow_step") or row.get("workflow_stage") or "").strip()
    step_id = str(current_step or persisted_step).strip() if persisted_step or workflow.get("flow_mode") == "explicit" else ""
    configured_step = next(
        (
            step
            for step in workflow.get("steps") or []
            if isinstance(step, Mapping) and str(step.get("id") or "").strip() == step_id
        ),
        None,
    )
    if configured_step and workflow.get("flow_mode") == "explicit":
        # Match WorkflowService's normalized action gate for published snapshots.
        configured_step = {**configured_step, "explicit_stage": True}
    status_code = str(
        (configured_step or {}).get("status")
        or (configured_step or {}).get("status_code")
        or DEFAULT_STEP_STATUS.get(step_id)
        or ""
    ).strip()
    return {"id": step_id, "status": status_code, "config": configured_step or {}}


def _status_for_workflow_context(context: Mapping[str, Any]) -> ProcessStatus | None:
    status_code = str(context.get("status") or "").strip()
    if status_code in {"WAITING_FOR_CORRECTION", "CORRECTION_REQUIRED"}:
        return ProcessStatus.RETURNED_FOR_CORRECTION
    try:
        return ProcessStatus(status_code)
    except ValueError:
        return None


def _primary_message(**state) -> tuple[str, str, str, str]:
    if state["status"] == ProcessStatus.PDF_GENERATION_FAILED:
        return (
            "Zgłoszenie zostało zapisane",
            "Dokument PDF nie jest jeszcze dostępny. Administrator może bezpiecznie ponowić jego przygotowanie.",
            "Nie wysyłaj formularza ponownie. Poczekaj na przygotowanie dokumentu.",
            "warning",
        )
    if state["rejected"]:
        return (
            "Wniosek został odrzucony",
            "Weryfikacja wniosku zakończyła się odrzuceniem.",
            "Sprawdź przekazane uzasadnienie. Jeśli formularz na to pozwala, popraw dane i wyślij wniosek ponownie.",
            "danger",
        )
    if state["correction"]:
        return (
            "Wniosek wymaga poprawy",
            "Przekazane dane lub dokument wymagają poprawy.",
            "Zapoznaj się z uwagami i wykonaj wskazaną korektę.",
            "warning",
        )
    if state["blocked"]:
        return (
            "Umowa nie może zostać wygenerowana",
            "Deklaracja została zweryfikowana, ale warunki wymagane do wygenerowania umowy nie zostały spełnione.",
            "Na tym etapie nie możesz wykonać kolejnej czynności. W razie pytań skontaktuj się z administratorem formularza.",
            "warning",
        )
    if state["status"] == ProcessStatus.FORM_SUBMITTED:
        return (
            "Wniosek został złożony",
            "Wniosek został zapisany i oczekuje na rozpoczęcie weryfikacji.",
            "Oczekuj na weryfikację przez urzędnika.",
            "neutral",
        )
    if state["status"] == ProcessStatus.WAITING_FOR_OFFICER_DECISION:
        return (
            "Wniosek oczekuje na decyzję",
            "Wniosek jest weryfikowany przez urzędnika.",
            "Nie musisz teraz wykonywać żadnych działań.",
            "neutral",
        )
    if not state["accepted"]:
        return (
            "Wniosek oczekuje na decyzję urzędnika",
            "Dokumenty będą dostępne po zakończeniu weryfikacji.",
            "Poczekaj na decyzję urzędnika.",
            "neutral",
        )
    if state["status"] == ProcessStatus.ACCEPTED_WAITING_FOR_ADDITIONAL_FIELDS:
        return (
            "Uzupełnij wymagane dane",
            "Wniosek został zaakceptowany. Uzupełnij dodatkowe informacje, aby kontynuować.",
            "Uzupełnij i zapisz wymagane pola.",
            "warning",
        )
    if state["status"] == ProcessStatus.DECLARATION_SIGNATURE_INVALID:
        return (
            "Podpis deklaracji wymaga poprawy",
            "Wgrany podpis deklaracji nie przeszedł weryfikacji.",
            "Podpisz deklarację ponownie i wgraj poprawny plik.",
            "danger",
        )
    if state["status"] == ProcessStatus.AGREEMENT_SIGNATURE_INVALID:
        return (
            "Podpis umowy wymaga poprawy",
            "Wgrany podpis umowy nie przeszedł weryfikacji.",
            "Podpisz umowę ponownie i wgraj poprawny plik.",
            "danger",
        )
    if state["agreement_completed"]:
        return (
            "Proces został zakończony",
            "Wszystkie wymagane dokumenty zostały prawidłowo obsłużone.",
            "Nie musisz wykonywać kolejnych czynności.",
            "success",
        )
    if state["beneficiary_signed"]:
        return (
            "Umowa oczekuje na podpis urzędu",
            "Podpisana umowa została przekazana i oczekuje na zakończenie obsługi po stronie urzędu.",
            "Poczekaj na podpis i potwierdzenie urzędu.",
            "neutral",
        )
    if state["status"] == ProcessStatus.TRAINING_SELECTION_OPEN:
        return (
            "Wybierz szkolenie",
            "Wybierz dostępne szkolenie, aby kontynuować proces.",
            "Wybierz szkolenie.",
            "warning",
        )
    if state["status"] == ProcessStatus.AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE:
        return (
            "Umowa jest gotowa do podpisania",
            "Pobierz umowę, podpisz ją elektronicznie i wgraj podpisany plik.",
            "Pobierz umowę, podpisz ją i wgraj podpisany plik w sekcji „Wgraj podpisane umowy”.",
            "warning",
        )
    if state["agreement_required"] and state["declaration_completed"]:
        if state["agreement_generated"]:
            return (
                "Umowa jest gotowa do podpisania",
                "Pobierz umowę, podpisz ją elektronicznie i wgraj podpisany plik.",
                "Pobierz umowę, podpisz ją i wgraj podpisany plik w sekcji „Wgraj podpisane umowy”.",
                "warning",
            )
        return (
            "Umowa jest gotowa do wygenerowania",
            "Deklaracja została zakończona poprawnie. Możesz przejść do wygenerowania umowy.",
            "Wygeneruj umowę.",
            "warning",
        )
    if state["declaration_required"] and not state["declaration_completed"]:
        if state["declaration_generated"]:
            return (
                "Deklaracja jest gotowa do podpisania",
                "Pobierz deklarację, podpisz ją elektronicznie i wgraj podpisany plik.",
                "Podpisz i wgraj deklarację.",
                "warning",
            )
        return (
            "Uzupełnij deklarację",
            "Wniosek został zaakceptowany. Uzupełnij deklarację, aby wygenerować dokument.",
            "Wypełnij deklarację.",
            "warning",
        )
    return (
        "Wniosek został zaakceptowany",
        "Wniosek przeszedł weryfikację.",
        "Nie musisz teraz wykonywać dodatkowych czynności.",
        "success",
    )


def _training_agreements(value) -> list[dict]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _active_training_agreements(row: Mapping[str, Any]) -> list[dict]:
    agreements = _training_agreements(row.get("training_agreements"))
    selected = _training_agreements(row.get("selected_trainings"))
    selected_ids = {str(item.get("id") or item.get("training_id") or "").strip() for item in selected}
    raw_selection = row.get("selected_trainings")
    snapshot_present = raw_selection is not None and str(raw_selection).strip() not in {"", "null", "None"}
    inactive = {
        "unselected", "cancelled", "cancelled_before_signed_agreement",
        "rejected", "inactive_without_signed_agreement", "removed",
    }
    result = []
    for agreement in agreements:
        nested = agreement.get("training") if isinstance(agreement.get("training"), dict) else {}
        training_id = str(nested.get("id") or agreement.get("training_id") or agreement.get("id") or "").strip()
        status = str(agreement.get("participant_status") or "")
        if status in inactive:
            continue
        if snapshot_present and training_id not in selected_ids:
            continue
        result.append(agreement)
    return result
