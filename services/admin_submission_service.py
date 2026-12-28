from __future__ import annotations

from datetime import datetime, time, timezone
from copy import deepcopy
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import logging

from models import Form, FormField, FormSubmission, SubmissionTraining
from models import SubmissionFile, SubmissionWorkflowEvent
from form_loader import FIELD_STAGE_INITIAL, extract_submission_data, form_definition_for_stage, prune_inactive_values
from services.form_submission_mapper import FORM_FIELD_MAP, FORM_SUBMISSION_COLUMNS, STATUS_DEFAULTS, build_submission_from_form, validate_required_submission_fields
from uuid import uuid4
from services.admin_form_service import normalize_admin_form_definition
from services.training_service import format_admin_value, parse_training_snapshots
from services.training_catalog_service import TrainingCatalogService
from services.workflow_service import current_workflow_step, workflow_status_label
from services.status_catalog import WORKFLOW_STATUS_LABELS
from services.file_metadata import resolve_pdf_storage_path
from services.form_option_service import (
    option_label_for_value,
    option_value,
)
from services.qualification_condition_service import normalize_yes_no_value

logger = logging.getLogger(__name__)


SUBMISSION_SORT_FIELDS = {
    "submission_id",
    "full_name",
    "nazwisko",
    "email",
    "telefon",
    "created_at",
    "form_slug",
    "process_status",
    "officer_decision",
    "workflow_stage",
}


def editable_submission_definition(form_config: dict) -> dict:
    """Expose only participant answers that can be changed without altering workflow state."""
    definition = form_definition_for_stage(form_config, FIELD_STAGE_INITIAL)
    excluded = {"file", "attachment", "training_selection", "repeatable_group", "checkbox"}
    technical_columns = set(STATUS_DEFAULTS) | {
        "id", "submission_id", "form_slug", "form_name", "form_version_id",
        "created_at", "updated_at", "access_token", "access_tokens", "data_json", "pdf_filename",
    }
    definition["fields"] = [
        field for field in definition.get("fields") or []
        if field.get("type") == "section" or (
            field.get("name") and field.get("name") != "confirm_qualification_change"
            and field.get("type") not in excluded
            and FORM_FIELD_MAP.get(str(field["name"]), str(field["name"])) not in technical_columns
            and not any(field.get(key) for key in ("readonly", "hidden", "system", "technical"))
        )
    ]
    definition.pop("signature", None)
    return definition


def submission_answer_values(submission: FormSubmission, form_config: dict) -> dict:
    values = dict(submission.data_json or {})
    for field in form_definition_for_stage(form_config, FIELD_STAGE_INITIAL).get("fields") or []:
        name = str(field.get("name") or "")
        if not name or name in values:
            continue
        column = FORM_FIELD_MAP.get(name, name)
        if column in FORM_SUBMISSION_COLUMNS and hasattr(submission, column):
            value = getattr(submission, column)
            if value is not None:
                values[name] = value.isoformat() if hasattr(value, "isoformat") else value
    return values


def submission_edit_block_reason(submission: FormSubmission, related_files) -> str:
    downstream_filenames = (
        "signed_pdf_filename", "declaration_filename", "declaration_signed_filename",
        "agreement_filename", "agreement_signed_filename",
    )
    def file_value(item, key):
        return item.get(key) if isinstance(item, dict) else getattr(item, key, None)

    if any(getattr(submission, key, "") for key in downstream_filenames) or (
        str(submission.training_agreements or "").strip() not in {"", "[]", "null"}
    ) or bool(submission.document_states) or any(
        file_value(item, "signed") or file_value(item, "status") == "signed"
        or str(file_value(item, "document_type") or "").startswith("signed_")
        or (file_value(item, "status") == "generated" and file_value(item, "document_type") != "form_pdf")
        for item in related_files
    ):
        return "Edycja jest zablokowana po podpisaniu lub wygenerowaniu dalszych dokumentów."
    return ""


def update_submission_answers(db, submission: FormSubmission, form_config: dict, request_form, *, actor, services) -> dict:
    """Validate and save editable answers with document regeneration and a value-free audit."""
    definition = editable_submission_definition(form_config)
    fields = [field for field in definition["fields"] if field.get("name")]
    if not fields:
        return {"ok": False, "errors": {"form": "Ten formularz nie ma pól dostępnych do edycji."}}
    related_files = db.query(SubmissionFile).filter(SubmissionFile.submission_id == submission.id).all()
    block_reason = submission_edit_block_reason(submission, related_files)
    if block_reason:
        return {"ok": False, "errors": {"form": block_reason}}
    allowed = {str(field["name"]) for field in fields}
    posted = {
        name: value for name, value in extract_submission_data(definition, request_form).items()
        if name in allowed
    }
    existing = submission_answer_values(submission, form_config)
    # SEC-019: an answer hidden by its server-evaluated condition is not written,
    # so it cannot gain a new value; its stored historical value stays untouched.
    active = prune_inactive_values(definition, {**existing, **posted})
    posted = {
        name: value for name, value in posted.items()
        if active.get(name) == value or name not in active
    }
    merged = prune_inactive_values(definition, {**existing, **posted})
    errors = services.submission_service._validate(definition, merged)
    mapped = build_submission_from_form(posted, definition)
    errors.update(services.submission_service._map_errors_to_form_fields(
        validate_required_submission_fields(mapped, definition), definition,
    ))
    if errors:
        return {"ok": False, "errors": errors, "values": merged}
    changed = sorted(name for name in posted if existing.get(name) != posted[name])
    if not changed:
        return {"ok": True, "changed": []}
    qualification_config = form_config.get("qualification_conditions")
    qualification_changed = False
    confirmed = False
    if qualification_config:
        evaluator = services.qualification_condition_service
        all_fields = evaluator.field_catalog(form_config)
        available_documents = {field["document_id"] for field in all_fields
                               if field.get("source") == "document" and field.get("name") in existing}
        before = evaluator.evaluate(qualification_config, existing, all_fields,
                                    stage="recheck", available_documents=available_documents)
        after = evaluator.evaluate(qualification_config, merged, all_fields,
                                   stage="recheck", available_documents=available_documents)
        before_passes = [(item["id"], item["passed"]) for item in before["results"]]
        after_passes = [(item["id"], item["passed"]) for item in after["results"]]
        qualification_changed = before_passes != after_passes
        confirmed = qualification_changed and request_form.get("confirm_qualification_change") == "1"
        if qualification_changed and not confirmed:
            return {
                "ok": False,
                "requires_qualification_confirmation": True,
                "values": merged,
                "changed": changed,
                "qualification_before": before,
                "qualification_after": after,
            }
        if not qualification_changed and any(item.get("field_name") in changed for item in after["results"]):
            history = list(existing.get("_qualification_history") or [])
            history.append(after)
            merged["_qualification"] = after
            merged["_qualification_history"] = history
    mapped_columns = build_submission_from_form(posted, definition)
    new_filename = f"{services.submission_service.build_pdf_filename(submission.form_slug, submission.submission_id)[:-4]}_edit_{uuid4().hex[:12]}.pdf"
    storage = services.submission_service.storage
    pdf_path = resolve_pdf_storage_path(storage, submission.form_slug, new_filename, "form_pdf", False)
    original_values = {column.name: deepcopy(getattr(submission, column.name))
                       for column in submission.__table__.columns}
    original_file_statuses = {item.id: item.status for item in related_files}
    try:
        pdf_bytes = services.submission_service._render_form_pdf_bytes(
            form_config, submission.submission_id, merged,
        )
        storage.save_pdf(submission.form_slug, new_filename, pdf_bytes,
                         document_type="form_pdf", signed=False)
        services.submission_document_service.add_generated_form_pdf_to_session(
            db, submission, new_filename, pdf_bytes, storage=storage,
        )
        for name in changed:
            column = FORM_FIELD_MAP.get(name, name)
            if column in FORM_SUBMISSION_COLUMNS and column not in {"id", "data_json"} and column in mapped_columns:
                setattr(submission, column, mapped_columns[column])
        submission.data_json = merged
        submission.pdf_filename = new_filename
        for item in related_files:
            if item.document_type == "form_pdf" and item.status == "generated":
                item.status = "superseded"
        db.add(SubmissionWorkflowEvent(
            submission_id=submission.id, public_submission_id=submission.submission_id,
            form_slug=submission.form_slug, previous_status=submission.process_status,
            new_status=submission.process_status, previous_step=submission.workflow_step or "",
            new_step=submission.workflow_step or "", actor_id=actor.id,
            actor_email=actor.email or "", actor_role=actor.role,
            reason="Edycja danych zgłoszenia", source="admin_submission_edit",
            side_effects={
                "changed_fields": changed,
                "pdf_regenerated": True,
                "qualification_changed": qualification_changed,
                "qualification_change_confirmed": confirmed,
            },
        ))
        db.commit()
    except Exception as exc:
        db.rollback()
        try:
            storage.delete(pdf_path, missing_ok=True)
        except Exception:
            logger.exception("admin_submission_edit_pdf_cleanup_failed submission_id=%s", submission.submission_id)
        raise RuntimeError("Nie udało się zapisać danych i PDF zgłoszenia.") from exc

    if confirmed:
        try:
            services.submission_service.reevaluate_qualification(
                submission.submission_id, form_config, actor_user_id=actor.id,
            )
        except Exception as exc:
            logger.exception("admin_submission_edit_recheck_failed submission_id=%s", submission.submission_id)
            # Recheck uses the repository's own transactions. Restore the edited
            # record and its document metadata if it cannot finish.
            db.rollback()
            db.refresh(submission)
            if submission.pdf_filename == new_filename:
                failed_status = submission.process_status
                failed_step = submission.workflow_step or ""
                for column, value in original_values.items():
                    if column != "id":
                        setattr(submission, column, value)
                db.query(SubmissionFile).filter(
                    SubmissionFile.submission_id == submission.id,
                    SubmissionFile.filename == new_filename,
                ).delete(synchronize_session=False)
                for item_id, status in original_file_statuses.items():
                    file_row = db.get(SubmissionFile, item_id)
                    if file_row is not None:
                        file_row.status = status
                db.add(SubmissionWorkflowEvent(
                    submission_id=submission.id,
                    public_submission_id=submission.submission_id,
                    form_slug=submission.form_slug,
                    previous_status=failed_status,
                    new_status=original_values["process_status"],
                    previous_step=failed_step,
                    new_step=original_values["workflow_step"] or "",
                    actor_id=actor.id,
                    actor_email=actor.email or "",
                    actor_role=actor.role,
                    reason="Wycofanie edycji po błędzie ponownej kwalifikacji",
                    source="admin_submission_edit_rollback",
                    side_effects={"pdf_regenerated": False},
                ))
                db.commit()
                try:
                    storage.delete(pdf_path, missing_ok=True)
                except Exception:
                    logger.exception("admin_submission_edit_pdf_cleanup_failed submission_id=%s", submission.submission_id)
            raise RuntimeError("Nie udało się dokończyć ponownej kwalifikacji.") from exc
    return {"ok": True, "changed": changed}


def admin_status_label(status_id: str, form: Form | None = None) -> str:
    form_config = normalize_admin_form_definition(form.definition_json or {}) if form else {}
    return workflow_status_label(status_id, form_config)


def submission_status_label(submission: FormSubmission, form: Form | None = None) -> str:
    version = getattr(submission, "form_version", None)
    definition = version.definition_json if version else (form.definition_json if form else {})
    return workflow_status_label(submission.process_status, definition or {})


def submission_step_label(submission: FormSubmission, form: Form | None = None) -> str:
    version = getattr(submission, "form_version", None)
    definition = version.definition_json if version else (form.definition_json if form else {})

    if not (
        getattr(submission, "workflow_step", None)
        or getattr(submission, "workflow_stage", None)
        or ((definition or {}).get("workflow") or {}).get("initial_step")
    ):
        return "-"

    step = current_workflow_step(submission, definition or {})

    if step == "auto_rejected":
        return workflow_status_label(
            str(submission.process_status or "AUTO_REJECTED"),
            definition or {},
        )

    return workflow_status_label(step, definition or {})


def submission_decision_label(submission: FormSubmission, form: Form | None = None) -> str:
    code = str(submission.officer_decision or "").strip()
    if not code:
        return "-"
    version = getattr(submission, "form_version", None)
    definition = version.definition_json if version else (form.definition_json if form else {})
    for decision in ((definition or {}).get("workflow") or {}).get("decision_types") or []:
        if str(decision.get("code") or "") == code:
            return str(decision.get("label") or code)
    return {"accepted": "Zaakceptowano", "rejected": "Odrzucono", "correction": "Do poprawy"}.get(code, code)


def build_status_filter_options(
    forms: list[Form] | Form | None,
    submissions: list[FormSubmission] | None = None,
) -> list[dict[str, str]]:
    """Build stable Polish status choices from each form workflow and stored rows."""
    form_list = [] if forms is None else (forms if isinstance(forms, list) else [forms])
    labels: dict[str, str] = {}
    for form in form_list:
        raw_definition = form.definition_json or {}
        definition = normalize_admin_form_definition({**raw_definition, "fields": raw_definition.get("fields") or []})
        workflow = definition.get("workflow") or {}
        raw_statuses = workflow.get("statuses") or []
        if isinstance(raw_statuses, dict):
            raw_statuses = [
                {"id": key, **(value if isinstance(value, dict) else {"label": value})}
                for key, value in raw_statuses.items()
            ]
        for status in raw_statuses if isinstance(raw_statuses, list) else []:
            if not isinstance(status, dict):
                continue
            code = str(status.get("id") or status.get("value") or "").strip()
            if code:
                labels.setdefault(code, str(status.get("label") or status.get("name") or admin_status_label(code, form)))
        for step in workflow.get("steps") or []:
            if not isinstance(step, dict) or step.get("active") is False:
                continue
            code = str(step.get("status") or step.get("status_code") or step.get("id") or "").strip()
            if code:
                labels.setdefault(
                    code,
                    str(step.get("admin_label") or step.get("user_label") or step.get("label") or step.get("name") or admin_status_label(code, form)),
                )

    # Forms without an explicit workflow use the complete platform catalog.
    # Custom workflows remain intentionally limited to their configured stages.
    if not labels:
        labels.update(WORKFLOW_STATUS_LABELS)
    for submission in submissions or []:
        code = str(submission.process_status or "").strip()
        if code:
            form = next((item for item in form_list if item.slug == submission.form_slug), None)
            labels.setdefault(code, admin_status_label(code, form))
    return [
        {"value": code, "label": label}
        for code, label in sorted(labels.items(), key=lambda item: (item[1].casefold(), item[0]))
    ]
    
def format_field_display_value(options, value):
    if isinstance(value, (list, tuple, set)):
        return " | ".join(
            option_label_for_value(options, item)
            for item in value
            if str(item).strip()
        )

    if options:
        return option_label_for_value(options, value)

    return format_admin_value(value)

def paginate_submissions(
    submissions: list[FormSubmission],
    page_value: Any,
    per_page_value: Any,
) -> tuple[list[FormSubmission], dict[str, int | bool]]:
    try:
        page = max(1, int(page_value or 1))
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = int(per_page_value or 50)
    except (TypeError, ValueError):
        per_page = 50
    per_page = min(200, max(10, per_page))
    total = len(submissions)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    start = (page - 1) * per_page
    return submissions[start : start + per_page], {
        "page": page,
        "per_page": per_page,
        "total": total,
        "pages": pages,
        "has_previous": page > 1,
        "has_next": page < pages,
    }


def submission_value(submission: FormSubmission, field_name: str) -> Any:
    data = submission.data_json or {}

    # Dla pól formularza data_json jest ważniejsze niż legacy kolumna modelu.
    if field_name in data:
        return data[field_name]

    if hasattr(submission, field_name):
        return getattr(submission, field_name)

    return ""

def format_submission_value(value: Any) -> str:
    if value is None:
        return ""

    if isinstance(value, (list, tuple, set)):
        return " | ".join(
            str(item).strip()
            for item in value
            if str(item).strip()
        )

    if isinstance(value, dict):
        selected = []

        for key, item_value in value.items():
            if item_value in (True, "Tak", "TAK", "true", "1", 1):
                selected.append(str(key))

        if selected:
            return " | ".join(selected)

        return " | ".join(
            str(item).strip()
            for item in value.values()
            if str(item).strip()
        )

    if isinstance(value, bool):
        return "Tak" if value else "Nie"

    return str(value)


def build_filter_fields(fields: list[FormField], submissions: list[FormSubmission]) -> list[tuple[str, str]]:
    technical_fields = [
        ("created_at", "Data utworzenia"),
        ("process_status", "Status procesu"),
        ("officer_decision", "Decyzja urzednika"),
        ("email", "E-mail"),
        ("nazwisko", "Nazwisko"),
        ("submission_id", "ID zgloszenia"),
    ]
    seen = {name for name, _ in technical_fields}
    result = list(technical_fields)
    for field in fields:
        if field.name not in seen:
            result.append((field.name, field.label or field.name))
            seen.add(field.name)
    for submission in submissions:
        for key in (submission.data_json or {}).keys():
            if not str(key).startswith("_") and key not in seen:
                result.append((key, key))
                seen.add(key)
    return result


SECTION_FIELDS = [
    ("Dane podstawowe", ["submission_id", "form_name", "created_at", "imiona", "nazwisko", "obywatelstwo", "wyksztalcenie"]),
    ("Dane kontaktowe", ["email", "telefon"]),
    ("Adres", ["wojewodztwo", "powiat", "gmina", "miejscowosc", "kod_pocztowy", "ulica", "nr_budynku", "nr_lokalu"]),
    ("Dane z PESEL", ["pesel", "data_urodzenia", "miejsce_urodzenia", "plec", "wiek"]),
    (
        "Deklaracje i oswiadczenia",
        [
            "zamieszkuje_lubuskie",
            "pracuje_lubuskie",
            "osoba_niepelnosprawna",
            "specjalne_potrzeby",
            "specjalne_potrzeby_opis",
            "mniejszosc_narodowa",
            "osoba_bezdomna",
            "niekorzystna_sytuacja",
            "dzial_wsparcia",
            "osw_regulamin",
            "osw_kryteria",
            "osw_finansowanie",
            "osw_brak_gwarancji",
            "osw_rodo",
            "osw_ewaluacja",
            "osw_zatrudnienie",
            "osw_monitoring",
            "osw_prawdziwosc",
            "deklaracja_18_lat",
            "deklaracja_lubuskie",
            "deklaracja_wlasna_inicjatywa",
            "deklaracja_brak_dzialalnosci",
            "deklaracja_brak_ksztalcenia",
            "deklaracja_obszar_wiejski",
            "deklaracja_niepelnosprawnosc",
            "deklaracja_umiejetnosci_podstawowe",
            "deklaracja_grupa_niekorzystna",
            "deklaracja_zgoda_wizerunek",
            "deklaracja_prawdziwosc_danych",
        ],
    ),
    (
        "Status zgloszenia",
        [
            "process_status",
            "workflow_step",
            "acceptance_required",
            "acceptance_email_sent",
            "declaration_required",
            "declaration_generated",
            "declaration_signed",
            "agreement_required",
            "agreement_blocked",
            "agreement_signed",
            "correction_required",
            "additional_fields_completed",
        ],
    ),
    (
        "Pliki i dokumenty",
        [
            "pdf_filename",
            "signed_pdf_filename",
            "declaration_filename",
            "declaration_signed_filename",
            "agreement_filename",
            "agreement_signed_filename",
            "signature_status",
            "signature_method",
        ],
    ),
    (
        "Decyzje urzednika",
        [
            "officer_decision",
            "officer_decision_reason",
            "officer_decision_email_requested",
            "officer_decision_email_sent",
            "decision_email_sent",
            "decision_email_sent_for",
        ],
    ),
]


TECHNICAL_FIELDS = {
    "id",
    "access_token",
    "data_json",
    "selected_trainings",
    "training_agreements",
    "signature_request_id",
    "updated_at",
}

# These values describe the submission process, not answers to form fields.
SYSTEM_DETAIL_FIELDS = set(STATUS_DEFAULTS) | {
    "submission_id", "form_name", "created_at", "declaration_required",
    "agreement_required", "correction_required",
}
SYSTEM_METADATA_FIELDS = SYSTEM_DETAIL_FIELDS | TECHNICAL_FIELDS | {
    "form_slug", "form_version_id", "deleted_at", "deleted_by_user_id",
    "assigned_to_user_id", "assigned_at", "assigned_by_user_id", "priority", "due_at",
    "correction_message", "correction_fields", "correction_requested_at",
    "correction_completed_at", "agreement_generated_at",
}

BUILTIN_SENSITIVE_FIELDS = {
    "imiona", "nazwisko", "obywatelstwo", "wyksztalcenie",
    "pesel", "data_urodzenia", "miejsce_urodzenia", "plec", "wiek",
    "telefon", "email", "wojewodztwo", "powiat", "gmina", "miejscowosc",
    "ulica", "nr_budynku", "nr_lokalu", "kod_pocztowy",
    "osoba_niepelnosprawna", "specjalne_potrzeby", "specjalne_potrzeby_opis",
    "mniejszosc_narodowa", "osoba_bezdomna", "niekorzystna_sytuacja",
}


DEFAULT_LABELS = {
    "submission_id": "ID zgloszenia",
    "form_name": "Formularz",
    "created_at": "Data utworzenia",
    "process_status": "Status procesu",
    "workflow_step": "Krok workflow",
    "officer_decision": "Decyzja urzednika",
    "officer_decision_reason": "Uzasadnienie decyzji",
    "selected_trainings": "Wybrane szkolenia",
}


def build_submission_detail_sections(
    form: Form,
    submission: FormSubmission,
    form_config: dict | None = None,
    *,
    include_sensitive: bool = True,
    timezone_name: str = "Europe/Warsaw",
) -> dict:
    form_config = normalize_admin_form_definition(form_config if form_config is not None else form.definition_json or {})
    labels = build_field_labels(form_config)
    options_by_field = build_field_options(form_config)
    
    checkbox_fields = {}
    grouped_checkboxes = set()

    field_groups = [form_config.get("fields") or []]

    documents = form_config.get("documents") or []
    if isinstance(documents, dict):
        documents = documents.values()

    for document in documents:
        if isinstance(document, dict):
            field_groups.append(document.get("fields") or [])

    configured_fields = {
        str(field["name"]): field
        for fields in field_groups for field in fields
        if isinstance(field, dict) and field.get("name")
    }
    configured_columns = {FORM_FIELD_MAP.get(name, name) for name in configured_fields}

    for fields in field_groups:
        section_checkboxes = []

        def finish_section():
            if len(section_checkboxes) > 1:
                grouped_checkboxes.update(section_checkboxes)
            section_checkboxes.clear()

        for field in fields:
            if not isinstance(field, dict):
                continue

            if field.get("type") == "section":
                finish_section()
                continue

            if field.get("type") != "checkbox":
                continue

            if field.get("consent") is True:
                continue

            name = str(field.get("name") or "").strip()
            if not name:
                continue

            checkbox_fields[name] = field
            section_checkboxes.append(name)

            if len(field.get("options") or []) > 1:
                grouped_checkboxes.add(name)

        finish_section()

    def display_submission_field(name, value):
        field = checkbox_fields.get(name)

        if name not in grouped_checkboxes or not field:
            if isinstance(value, bool):
                return format_admin_value(value)
            return format_field_display_value(
                options_by_field.get(name), value
            )

        options = field.get("options") or []

        if len(options) > 1:
            selected = (
                value if isinstance(value, (list, tuple, set))
                else [value] if value not in (None, "")
                else []
            )
            return " | ".join(
                option_label_for_value(options, item)
                for item in selected
                if str(item).strip()
            )

        checked = normalize_yes_no_value(value) is True

        if not checked and len(options) == 1:
            checked = (
                str(value or "").strip()
                == option_value(options[0])
            )

        return "✓" if checked else ""

    classified_fields = {
        name for name, field in configured_fields.items()
        if str(field.get("data_classification") or field.get("sensitivity") or "normal") != "normal"
    }
    sensitive_fields = BUILTIN_SENSITIVE_FIELDS | classified_fields | {
        name for name in configured_fields
        if FORM_FIELD_MAP.get(name, name) in BUILTIN_SENSITIVE_FIELDS
    }
    columns = list(submission.__table__.columns)
    column_values = {column.name: getattr(submission, column.name) for column in columns}
    saved_answers = submission.data_json or {}
    row = {**column_values, **saved_answers}

    def item_for(name, value, *, historical=False):
        if is_empty_admin_value(value):
            return None
        if not include_sensitive and (historical or name in sensitive_fields):
            display_value = "Dane ukryte — brak uprawnienia"
        elif name == "created_at":
            display_value = format_business_datetime(value, "%d.%m.%Y %H:%M", timezone_name=timezone_name)
        else:
            display_value = display_submission_field(name, value)
            if name in grouped_checkboxes and not display_value:
                return None
        return {"label": labels.get(name, DEFAULT_LABELS.get(name, name)), "value": display_value}

    used_fields: set[str] = set()
    sections = []
    for title, field_names in SECTION_FIELDS:
        items = []
        for field_name in field_names:
            if field_name not in SYSTEM_DETAIL_FIELDS and field_name not in configured_fields:
                continue
            value = column_values.get(field_name) if field_name in SYSTEM_DETAIL_FIELDS else row.get(field_name)
            item = item_for(field_name, value)
            if item is not None:
                items.append(item)
            used_fields.add(field_name)
        if items:
            sections.append({"title": title, "items": items})

    dynamic_items = []
    for key in configured_fields:
        if key in used_fields or key in SYSTEM_METADATA_FIELDS:
            continue
        item = item_for(key, row.get(key, column_values.get(FORM_FIELD_MAP.get(key, key))))
        if item is not None:
            dynamic_items.append(item)
        used_fields.add(key)
    if dynamic_items:
        sections.append({"title": "Dodatkowe dane formularza", "items": dynamic_items})

    historical_items = []
    for key, value in saved_answers.items():
        if (str(key).startswith("_") or key in configured_columns or key in SYSTEM_METADATA_FIELDS
                or is_empty_admin_value(value)):
            continue
        item = item_for(key, value, historical=True)
        if item is not None:
            historical_items.append(item)
        used_fields.add(key)
    for column in columns:
        key = column.name
        if (key in used_fields or key in configured_columns
                or key in SYSTEM_METADATA_FIELDS):
            continue
        value = column_values[key]
        default = getattr(column, "default", None)
        if (is_empty_admin_value(value) or (default is None and value is False)
                or (default is not None and getattr(default, "is_scalar", False) and value == default.arg)):
            continue
        item = item_for(key, value, historical=True)
        if item is not None:
            historical_items.append(item)
    if historical_items:
        sections.append({"title": "Historyczne odpowiedzi", "items": historical_items})

    technical_items = [
        {"label": key, "value": format_admin_value(value)}
        for key, value in column_values.items()
        if key in TECHNICAL_FIELDS and key not in {"access_token", "data_json"} and not is_empty_admin_value(value)
    ]
    return {
        "sections": sections,
        "trainings": parse_training_snapshots(submission.selected_trainings),
        "technical_items": technical_items,
        "qualification": build_qualification_detail(submission.data_json or {}, form_config) if include_sensitive else None,
    }


def build_qualification_detail(data_json: dict, form_config: dict | None = None) -> dict | None:
    evaluation = data_json.get("_qualification") if isinstance(data_json, dict) else None
    if not isinstance(evaluation, dict):
        return None
    results = []
    options_by_field = build_field_options(form_config or {})
    for item in evaluation.get("results") or []:
        if not isinstance(item, dict):
            continue
        results.append(
            {
                "field_label": item.get("field_label") or item.get("field_name") or "Warunek",
                "operator": item.get("operator") or "",
                "expected_value": option_label_for_value(options_by_field.get(item.get("field_name")), item.get("expected_value")) if item.get("field_name") in options_by_field else format_admin_value(item.get("expected_value")),
                "actual_value": option_label_for_value(options_by_field.get(item.get("field_name")), item.get("actual_value")) if item.get("field_name") in options_by_field else format_admin_value(item.get("actual_value")),
                "passed": bool(item.get("passed")),
                "officer_message": str(item.get("officer_message") or ""),
            }
        )
    return {
        "enabled": bool(evaluation.get("enabled")),
        "passed": bool(evaluation.get("passed")),
        "evaluated_at": evaluation.get("evaluated_at") or "",
        "user_message": str(evaluation.get("user_message") or ""),
        "results": results,
    }


def build_field_labels(form_config: dict) -> dict[str, str]:
    labels = dict(DEFAULT_LABELS)
    for field in form_config.get("fields") or []:
        if field.get("name"):
            labels[field["name"]] = field.get("label") or field["name"]
    documents = form_config.get("documents") or []
    if isinstance(documents, dict):
        documents = documents.values()
    for document in documents:
        if not isinstance(document, dict):
            continue
        for field in document.get("fields") or []:
            if isinstance(field, dict) and field.get("name"):
                labels[field["name"]] = field.get("label") or field["name"]
    return labels


def build_field_options(form_config: dict) -> dict[str, list]:
    result: dict[str, list] = {}
    fields = list(form_config.get("fields") or [])
    documents = form_config.get("documents") or []
    if isinstance(documents, dict):
        documents = documents.values()
    for document in documents:
        if isinstance(document, dict):
            fields.extend(document.get("fields") or [])
    for field in fields:
        if isinstance(field, dict) and field.get("name") and field.get("options"):
            result[str(field["name"])] = list(field.get("options") or [])
    return result


def is_empty_admin_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (list, dict)):
        return not value
    return False


def build_training_filter_options(db, form: Form) -> list[dict[str, str]]:
    """Include current catalog entries and historical IDs belonging to this form."""
    from sqlalchemy import select

    catalog = TrainingCatalogService().get_available_trainings_for_form(form, active_only=False)
    rows = db.execute(
        select(SubmissionTraining)
        .join(FormSubmission, FormSubmission.id == SubmissionTraining.submission_id)
        .where(FormSubmission.form_slug == form.slug, FormSubmission.deleted_at.is_(None))
    ).scalars().all()
    historical = {}
    for row in rows:
        historical.setdefault(row.training_id, row)
    legacy = {}
    submissions = db.execute(
        select(FormSubmission).where(FormSubmission.form_slug == form.slug,
                                     FormSubmission.deleted_at.is_(None))
    ).scalars()
    for submission in submissions:
        for snapshot in parse_training_snapshots(submission.selected_trainings):
            training_id = str(snapshot.get("id") or "").strip()
            if training_id:
                legacy.setdefault(training_id, str(snapshot.get("name") or training_id))
    options = {}
    for item in catalog:
        training_id = str(item.get("id") or "")
        if training_id and (not item.get("archived") or training_id in historical):
            options[training_id] = str(item.get("name") or training_id)
    for training_id, row in historical.items():
        if training_id not in options:
            options[training_id] = str(
                row.training_name_snapshot or (row.training_snapshot or {}).get("name") or training_id
            )
    for training_id, name in legacy.items():
        options.setdefault(training_id, name)
    return [
        {"id": training_id, "name": name}
        for training_id, name in sorted(options.items(), key=lambda item: (item[1].casefold(), item[0]))
    ]


def filter_submissions_by_training(db, submissions: list[FormSubmission], form: Form, training_id: str) -> list[FormSubmission]:
    """Match selected training IDs, excluding cancelled or withdrawn participation."""
    from sqlalchemy import select

    training_id = str(training_id or "").strip()
    if not training_id or not submissions:
        return submissions
    inactive = {
        "cancelled", "cancelled_before_signed_agreement", "unselected",
        "removed", "rejected", "inactive_without_signed_agreement",
    }
    rows = db.execute(
        select(SubmissionTraining.submission_id, SubmissionTraining.status, SubmissionTraining.unselected_at)
        .join(FormSubmission, FormSubmission.id == SubmissionTraining.submission_id)
        .where(FormSubmission.form_slug == form.slug, FormSubmission.deleted_at.is_(None),
               SubmissionTraining.training_id == training_id)
    ).all()
    recorded_ids = {row.submission_id for row in rows}
    selected_ids = {
        row.submission_id for row in rows
        if row.status not in inactive and row.unselected_at is None
    }
    return [
        submission for submission in submissions
        if submission.id in selected_ids or (
            submission.id not in recorded_ids
            and any(str(item.get("id") or "") == training_id
                    for item in parse_training_snapshots(submission.selected_trainings))
        )
    ]


def filter_submissions(
    submissions: list[FormSubmission],
    args,
    *,
    timezone_name: str = "Europe/Warsaw",
) -> list[FormSubmission]:
    q = str(args.get("q") or "").strip().lower()
    status = str(args.get("status") or "").strip()
    field = str(args.get("field") or "").strip()
    operator = str(args.get("operator") or "contains").strip()
    value = str(args.get("value") or "").strip()
    value_to = str(args.get("value_to") or "").strip()
    date_from = parse_date_value(args.get("date_from"))
    date_to = parse_date_value(args.get("date_to"))
    submission_id = str(args.get("submission_id") or "").strip().casefold()
    full_name = str(args.get("full_name") or "").strip().casefold()
    email = str(args.get("email") or "").strip().casefold()
    phone = str(args.get("telefon") or args.get("phone") or "").strip().casefold()
    form_slug = str(args.get("form_slug") or "").strip()
    workflow_stage = str(args.get("workflow_stage") or "").strip().casefold()

    def matches(submission: FormSubmission) -> bool:
        if status and submission.process_status != status:
            return False
        if form_slug and submission.form_slug != form_slug:
            return False
        if submission_id and submission_id not in str(submission.submission_id or "").casefold():
            return False
        name_value = " ".join(
            part for part in [str(getattr(submission, "imiona", "") or ""), str(getattr(submission, "nazwisko", "") or "")] if part
        ).casefold()
        if full_name and full_name not in name_value:
            return False
        if email and email not in str(submission.email or "").casefold():
            return False
        if phone and phone not in str(getattr(submission, "telefon", "") or "").casefold():
            return False
        stage_value = current_workflow_step(submission).casefold()
        if workflow_stage and workflow_stage not in stage_value:
            return False
        if (date_from or date_to) and not matches_created_at_range(
            submission.created_at,
            date_from,
            date_to,
            timezone_name=timezone_name,
        ):
            return False
        if field and not matches_field_filter(submission_value(submission, field), operator, value, value_to):
            return False
        if not q:
            return True
        haystack = [
            submission.submission_id,
            submission.email,
            submission.nazwisko,
            submission.process_status,
            submission.officer_decision,
            *(str(item) for item in (submission.data_json or {}).values()),
        ]
        return any(q in str(item).lower() for item in haystack)

    return [submission for submission in submissions if matches(submission)]


def matches_created_at_range(raw_value, date_from, date_to, *, timezone_name: str = "Europe/Warsaw") -> bool:
    if not raw_value:
        return False
    try:
        local_zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        local_zone = timezone.utc
    value = raw_value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    local_value = value.astimezone(local_zone)
    if date_from:
        start = datetime.combine(date_from, time.min, tzinfo=local_zone)
        if local_value < start:
            return False
    if date_to:
        end = datetime.combine(date_to, time.max, tzinfo=local_zone)
        if local_value > end:
            return False
    return True


def format_business_datetime(raw_value, format_string: str = "%Y-%m-%d %H:%M", *, timezone_name: str = "Europe/Warsaw") -> str:
    """Format a stored UTC timestamp in the configured business timezone."""
    if not raw_value:
        return ""
    try:
        local_zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        local_zone = timezone.utc
    value = raw_value
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return str(raw_value)
    if not isinstance(value, datetime):
        return str(raw_value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(local_zone).strftime(format_string)


def matches_field_filter(raw_value: Any, operator: str, expected: str, expected_to: str = "") -> bool:
    value_text = "" if raw_value is None else str(raw_value)
    value_lower = value_text.lower()
    expected_lower = expected.lower()
    operator = operator or "contains"

    if operator == "empty":
        return value_text.strip() == ""
    if operator == "not_empty":
        return value_text.strip() != ""
    if operator == "equals":
        return value_lower == expected_lower
    if operator == "not_equals":
        return value_lower != expected_lower
    if operator == "not_contains":
        return expected_lower not in value_lower
    if operator == "date_range":
        return matches_date_range(raw_value, expected, expected_to)
    return expected_lower in value_lower


def matches_date_range(raw_value: Any, expected_from: str, expected_to: str) -> bool:
    value_date = parse_date_value(raw_value)
    if not value_date:
        return False
    from_date = parse_date_value(expected_from)
    to_date = parse_date_value(expected_to)
    if from_date and value_date < from_date:
        return False
    if to_date and value_date > to_date:
        return False
    return True


def parse_date_value(value: Any):
    if not value:
        return None
    if hasattr(value, "date"):
        return value.date()
    text = str(value).strip()
    for candidate in [text, text[:10]]:
        try:
            return datetime.fromisoformat(candidate).date()
        except ValueError:
            continue
    return None


def sort_submissions(submissions: list[FormSubmission], sort_field: str, direction: str) -> list[FormSubmission]:
    sort_field = sort_field if sort_field in SUBMISSION_SORT_FIELDS else "created_at"
    direction = direction if direction in {"asc", "desc"} else "desc"
    reverse = direction == "desc"

    def sort_key(submission: FormSubmission):
        if sort_field == "full_name":
            value = f"{getattr(submission, 'imiona', '') or ''} {getattr(submission, 'nazwisko', '') or ''}".strip()
        elif sort_field == "workflow_stage":
            value = current_workflow_step(submission)
        else:
            value = submission_value(submission, sort_field)
        return "" if value is None else str(value).lower()

    if sort_field == "created_at":
        return sorted(submissions, key=lambda item: item.created_at or datetime.min, reverse=reverse)
    return sorted(submissions, key=sort_key, reverse=reverse)
