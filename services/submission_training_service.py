from __future__ import annotations

import json
import time
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Mapping

from flask import current_app, has_app_context
from sqlalchemy import func, or_, select, text

from models import Form, FormSubmission, SubmissionFile, SubmissionTraining, SubmissionWorkflowEvent
from services.process_service import ProcessStatus
from services.workflow_state_service import final_outcome_for_status
from services.training_catalog_service import TrainingCatalogService
from services.training_service import (
    format_price_pln,
    parse_capacity,
    parse_decimal_price,
    parse_training_snapshots,
)


ACTIVE_STATUSES = {
    "selected",
    "agreement_generated",
    "agreement_downloaded",
    "agreement_waiting_for_beneficiary_signature",
    "agreement_uploaded_by_beneficiary",
    "agreement_waiting_for_office_signature",
    "agreement_signed_by_office",
    "locked",
}
LOCKING_STATUSES = {
    "agreement_uploaded_by_beneficiary",
    "agreement_waiting_for_office_signature",
    "agreement_signed_by_office",
    "locked",
}
RESELECTABLE_STATUSES = {"removed", "cancelled", "unselected", "cancelled_before_signed_agreement"}
PARTICIPANT_STATUS_LABELS = {
    "selected": "Wybrane",
    "agreement_generated": "Umowa wygenerowana",
    "agreement_downloaded": "Umowa pobrana",
    "agreement_waiting_for_beneficiary_signature": "Umowa oczekuje na podpis beneficjenta",
    "agreement_uploaded_by_beneficiary": "Podpisana umowa wgrana",
    "agreement_waiting_for_office_signature": "Umowa oczekuje na podpis urzędu",
    "agreement_signed_by_office": "Umowa podpisana przez urząd",
    "locked": "Zablokowane",
    "cancelled": "Anulowane",
    "removed": "Usunięte operacyjnie",
    "unselected": "Odznaczone przed podpisaniem umowy",
    "cancelled_before_signed_agreement": "Odznaczone przed podpisaniem umowy",
}

AGREEMENT_STAGE_LABELS = {
    "awaiting_generation": "Oczekuje na wygenerowanie umowy",
    "awaiting_participant": "Oczekuje na podpis uczestnika",
    "awaiting_office": "Oczekuje na podpis urzędu",
    "office_signed": "Umowa podpisana przez urząd",
}


class TrainingSelectionError(ValueError):
    pass


def lock_form_seats(db, form_slug: str) -> Form | None:
    """Serialize seat and limit changes of one form; returns the form as last committed (SEC-045).

    Take this lock before reading the catalog or counting seats, and before locking submissions.
    """
    if db.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE; a no-op write makes concurrent writers wait instead.
        db.execute(text("UPDATE forms SET slug = slug WHERE slug = :slug"), {"slug": form_slug})
    return db.execute(
        select(Form).where(Form.slug == form_slug).with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def occupied_seats(db, form_slug: str, training_id: str, *, exclude_submission_id: int | None = None) -> int:
    query = (
        select(func.count(SubmissionTraining.id))
        .join(FormSubmission, FormSubmission.id == SubmissionTraining.submission_id)
        .where(
            FormSubmission.form_slug == form_slug,
            FormSubmission.deleted_at.is_(None),
            SubmissionTraining.training_id == training_id,
            or_(SubmissionTraining.is_locked.is_(True), SubmissionTraining.status.in_(LOCKING_STATUSES)),
        )
    )
    if exclude_submission_id is not None:
        query = query.where(FormSubmission.id != exclude_submission_id)
    return db.execute(query).scalar_one()


def _catalog_by_id(form_or_definition) -> dict[str, dict]:
    field = TrainingCatalogService.get_training_field(form_or_definition) or {}
    return {item["id"]: item
            for item in TrainingCatalogService.get_trainings_for_field(field, active_only=False)}


def seat_limit(form, training_id: str, snapshot: Mapping[str, Any] | None) -> int | None:
    """Current catalog limit; the limit stored at selection only applies outside the catalog."""
    training = _catalog_by_id(form).get(training_id) or snapshot or {}
    return parse_capacity(training.get("capacity"))


def reject_limit_below_occupied(db, form_slug: str, current_definition, updated_definition, *,
                                skip_ids: set[str] = frozenset()) -> None:
    """Refuse to lower a limit below the seats already taken. Call under lock_form_seats."""
    current = _catalog_by_id(current_definition)
    for training_id, training in _catalog_by_id(updated_definition).items():
        limit = training["capacity"]
        if limit is None or training_id in skip_ids:
            continue
        previous = current.get(training_id, {}).get("capacity")
        if previous is not None and limit >= previous:
            continue  # Historical excess: unchanged or raised limits stay editable.
        occupied = occupied_seats(db, form_slug, training_id)
        if limit < occupied:
            raise TrainingSelectionError(
                f"Nie można ustawić limitu {limit} dla szkolenia „{training['name']}”: "
                f"zajęte miejsca: {occupied}. "
                "Podaj limit nie niższy niż liczba zajętych miejsc albo najpierw zwolnij miejsca."
            )


class SubmissionTrainingService:
    @staticmethod
    def agreement_stage(status: str) -> str | None:
        """Current agreement stage from the active participation, never old files."""
        if status == "agreement_signed_by_office":
            return "office_signed"
        if status in {"agreement_uploaded_by_beneficiary", "agreement_waiting_for_office_signature"}:
            return "awaiting_office"
        if status in {"agreement_generated", "agreement_downloaded", "agreement_waiting_for_beneficiary_signature", "locked"}:
            return "awaiting_participant"
        if status == "selected":
            return "awaiting_generation"
        return None

    @classmethod
    def agreement_stage_label(cls, status: str) -> str:
        stage = cls.agreement_stage(status)
        return AGREEMENT_STAGE_LABELS.get(stage, "Anulowana")

    @classmethod
    def agreement_stages_for_submission(cls, db, public_submission_id: str) -> dict[str, str]:
        rows = db.query(SubmissionTraining).join(
            FormSubmission, FormSubmission.id == SubmissionTraining.submission_id
        ).filter(FormSubmission.submission_id == public_submission_id).all()
        return {row.training_id: cls.agreement_stage(row.status) for row in rows
                if cls.agreement_stage(row.status)}

    @staticmethod
    def open_selection_stage(db, form, submission) -> bool:
        from services.form_version_service import FormVersionService

        definition = FormVersionService().public_definition_for_submission(db, form, submission)
        field = SubmissionTrainingService.selection_field(form, definition) if definition is not None else None
        if not field or not field.get("enabled", True):
            return False
        submission.process_status = ProcessStatus.TRAINING_SELECTION_OPEN.value
        db.flush()
        return True

    @staticmethod
    def selection_definition(form, submission):
        """Read rules from the immutable version, with legacy-only fallback."""
        version = getattr(submission, "form_version", None)
        if getattr(submission, "form_version_id", None):
            if (version is None or getattr(version, "status", None) not in {"published", "archived"}
                    or getattr(version, "form_id", None) != getattr(form, "id", None)):
                return None
            return version.definition_json or {}
        versions = getattr(form, "versions", None) or []
        if versions:
            eligible = [item for item in versions if item.status in {"published", "archived"}]
            return eligible[0].definition_json or {} if len(eligible) == 1 else None
        return form.definition_json or {}

    @staticmethod
    def is_training_selection_unlocked(form, submission) -> bool:
        """Keep public selection closed until a required declaration is verified."""
        definition = SubmissionTrainingService.selection_definition(form, submission)
        if definition is None:
            return False
        documents = definition.get("documents") or []
        declaration = (
            documents.get("declaration") if isinstance(documents, dict)
            else next((item for item in documents if isinstance(item, Mapping) and item.get("id") == "declaration"), None)
        )
        declaration_enabled = isinstance(declaration, Mapping) and declaration.get("enabled", True)
        required = declaration_enabled or str(getattr(submission, "declaration_required", "") or "").strip().lower() in {"tak", "true", "1"}
        if not required:
            return True
        return str(getattr(submission, "declaration_signature_valid", "") or "").strip().lower() in {"tak", "true", "1"}

    @classmethod
    def can_select(cls, form, submission, field=None, *, document_collection=False) -> bool:
        definition = cls.selection_definition(form, submission)
        if definition is None:
            return False
        if field is None:
            field = cls.selection_field(form, definition)
        upgrade_needs_correction = bool(((submission.data_json or {}).get("_form_version_upgrade") or {}).get("invalid_training_ids"))
        return bool(field and field.get("enabled", True) and (form.training_selection_open or upgrade_needs_correction)
                    and (document_collection or cls.is_training_selection_unlocked(form, submission)))

    @staticmethod
    def selection_field(form, definition):
        """Versioned selection rules with the current operational catalog."""
        field = TrainingCatalogService.get_training_field(definition)
        if field is None:
            return None
        field = deepcopy(field)
        current = TrainingCatalogService.get_training_field(form)
        field["catalog"] = deepcopy((current or {}).get("catalog") or [])
        field["enabled"] = bool(field.get("enabled", True) and (current or {}).get("enabled", True))
        return field

    def public_view(self, db, form, submission, field, availability):
        view = self.selection_view(db, submission, field, availability)
        currency = str(field.get("currency") or "PLN")
        return {**view, "field": field, "submission": submission,
            "selection_open": self.can_select(form, submission, field),
            **{f"{key}_formatted": format_price_pln(value, currency) if value is not None else None
               for key, value in view["summary"].items() if key.startswith("limit_")}}

    def save_public(self, db, form, submission, field, selected_ids, availability, *, definition, document_workflow):
        if not self.can_select(form, submission, field):
            raise TrainingSelectionError("Wybór szkoleń jest zamknięty.")
        self.synchronize_legacy(db, submission)
        rows = db.query(SubmissionTraining).filter_by(submission_id=submission.id).all()
        protected = {row.training_id for row in rows if row.is_locked or row.status in LOCKING_STATUSES}
        if protected - set(selected_ids):
            raise TrainingSelectionError("Nie można odznaczyć zablokowanego szkolenia.")
        previous = str(submission.selected_trainings or "[]")
        previously_selected = {row.training_id for row in rows if row.status in ACTIVE_STATUSES or row.is_locked}
        previous_status, previous_step = submission.process_status, submission.workflow_step
        reselected_ids = {row.training_id for row in rows
                          if row.status in RESELECTABLE_STATUSES and not row.is_locked
                          and row.training_id in selected_ids}
        self.save(db, submission, field, selected_ids, availability, advance_workflow=False)
        if reselected_ids or parse_training_snapshots(previous) != parse_training_snapshots(submission.selected_trainings):
            states = submission.document_states or {}
            if float(states.get("document_operation_until") or 0) > time.time():
                raise TrainingSelectionError("Dokument jest już przetwarzany. Odśwież status za chwilę.")
            document_workflow.training_selection_changed(
                db, submission, definition, field, reselected_ids=reselected_ids)
            newly_selected = {
                item["id"] for item in parse_training_snapshots(submission.selected_trainings)
            } - previously_selected
            if newly_selected:
                self._resume_agreement_stage(submission, definition)
            data = dict(submission.data_json or {})
            data[str(field.get("name") or "selected_trainings")] = submission.selected_trainings
            submission.data_json = data
            db.add(SubmissionWorkflowEvent(submission_id=submission.id,
                public_submission_id=submission.submission_id, form_slug=submission.form_slug,
                previous_status=previous_status, new_status=submission.process_status,
                previous_step=previous_step, new_step=submission.workflow_step,
                actor_role="participant", source="training_selection_saved",
                reason="Wybór szkoleń został zapisany."))

    @staticmethod
    def _resume_agreement_stage(submission, definition):
        """Reopen the contract stage after a final outcome, in the same selection transaction."""
        from services.documents.document_workflow_service import is_document_step, step_documents

        steps = (definition.get("workflow") or {}).get("steps") or []
        current = next((step for step in steps if step.get("id") == submission.workflow_step), {})
        if not current.get("final") and submission.process_status not in {
            ProcessStatus.PROCESS_COMPLETED.value, ProcessStatus.AGREEMENT_SIGNED_BY_OFFICE.value,
        }:
            return
        agreement_step = next((step for step in steps if is_document_step(step) and any(
            document.get("id") in {"agreement", "training_agreement"}
            for document in step_documents(definition, step)
        )), None)
        if agreement_step is None:
            documents = definition.get("documents") or []
            configured_agreement = any(
                document.get("id") in {"agreement", "training_agreement"}
                and document.get("enabled", True)
                for document in (documents.values() if isinstance(documents, Mapping) else documents)
                if isinstance(document, Mapping)
            )
            if not configured_agreement and str(submission.agreement_required or "").strip().lower() != "tak":
                return
            agreement_step = next((step for step in steps if
                step.get("document_id") in {"agreement", "training_agreement"}
                and step.get("type") in {"generate_document", "generate_documents"}
            ), None)
        status = str((agreement_step or {}).get("status") or ProcessStatus.AGREEMENT_READY.value)
        if agreement_step:
            submission.workflow_step = submission.workflow_stage = agreement_step["id"]
        submission.process_status = status
        submission.final_outcome = final_outcome_for_status(status).value

    def synchronize_legacy(self, db, submission) -> None:
        rows = {
            row.training_id: row
            for row in db.query(SubmissionTraining)
            .filter(SubmissionTraining.submission_id == submission.id)
            .all()
        }
        for snapshot in parse_training_snapshots(submission.selected_trainings):
            training_id = str(snapshot.get("id") or "").strip()
            if training_id in rows:
                continue
            row = self._new_row(submission.id, snapshot)
            rows[row.training_id] = row
            db.add(row)
        try:
            agreements = json.loads(str(submission.training_agreements or "[]"))
        except (TypeError, json.JSONDecodeError):
            agreements = []
        now = datetime.now(timezone.utc)
        for agreement in agreements:
            if not isinstance(agreement, Mapping) or not agreement.get("signature_valid"):
                continue
            training_id = str(
                agreement.get("training_id") or agreement.get("id") or ""
            ).strip()
            row = rows.get(training_id)
            if row is None or row.is_locked or row.status not in ACTIVE_STATUSES:
                continue
            row.status = "agreement_uploaded_by_beneficiary"
            row.is_locked = True
            row.locked_at = now
            row.signed_agreement_uploaded_at = now
            row.locked_by_event = "legacy_signed_agreement"
            row.agreement_id = str(agreement.get("id") or training_id)
        if str(submission.process_status or "") == ProcessStatus.AGREEMENT_SIGNED_BY_OFFICE.value:
            office_keys = {
                str(file.training_key or "")
                for file in db.query(SubmissionFile).filter(
                    SubmissionFile.submission_id == submission.id,
                    SubmissionFile.document_type == "agreement_signed_by_office",
                    SubmissionFile.status == "signed",
                ).all()
            }
            locked_rows = [row for row in rows.values() if row.is_locked]
            for row in locked_rows:
                if str(row.agreement_id or row.training_id) in office_keys or row.training_id in office_keys or (
                    not office_keys and len(locked_rows) == 1
                ):
                    row.status = "agreement_signed_by_office"
        db.flush()

    def refresh_selection_mirror(self, db, submission, field: Mapping[str, Any]) -> None:
        """Keep legacy selection fields derived from active participation rows."""
        rows = db.query(SubmissionTraining).filter(
            SubmissionTraining.submission_id == submission.id
        ).order_by(SubmissionTraining.id).all()
        selected = [
            self._row_snapshot(row, field) for row in rows
            if row.status in ACTIVE_STATUSES or row.is_locked
        ]
        serialized = json.dumps(selected, ensure_ascii=False)
        submission.selected_trainings = serialized
        data = dict(submission.data_json or {})
        names = {"selected_trainings", str(field.get("name") or "selected_trainings")}
        version_field = TrainingCatalogService.get_training_field(
            (submission.form_version.definition_json if submission.form_version else {}) or {}
        )
        if version_field:
            names.add(str(version_field.get("name") or "selected_trainings"))
        for name in names:
            if name in data:
                data[name] = selected if isinstance(data[name], list) else serialized
        submission.data_json = data

    def summary(self, db, submission, field: Mapping[str, Any]) -> dict[str, Any]:
        self.synchronize_legacy(db, submission)
        rows = db.query(SubmissionTraining).filter(SubmissionTraining.submission_id == submission.id).order_by(SubmissionTraining.id).all()
        catalog = {
            item["id"]: item
            for item in TrainingCatalogService.get_trainings_for_field(
                field,
                active_only=False,
            )
        }
        try:
            raw_agreements = json.loads(str(submission.training_agreements or "[]"))
        except (TypeError, json.JSONDecodeError):
            raw_agreements = []
        agreements = {
            str(item.get("id") or item.get("training_id") or ""): item
            for item in raw_agreements
            if isinstance(item, Mapping)
        }
        office_signed_filenames = {
            (str(file.training_key or ""), file.filename) for file in db.query(SubmissionFile).filter(
                SubmissionFile.submission_id == submission.id,
                SubmissionFile.document_type == "agreement_signed_by_office",
                SubmissionFile.status == "signed",
            ).all()
            if (file.signature_validation_result or {}).get("assignment_status") == "EXACT_FILENAME_MATCH"
        }
        cancelled_agreement_keys = set(db.execute(select(SubmissionFile.training_key).where(
            SubmissionFile.submission_id == submission.id,
            SubmissionFile.document_type.like("%agreement%"),
            SubmissionFile.status == "cancelled",
        )).scalars())
        items = []
        history_items = []
        for row in rows:
            price = parse_decimal_price(row.training_price_snapshot) or Decimal("0.00")
            source = {
                **catalog.get(row.training_id, {}),
                **dict(row.training_snapshot or {}),
            }
            currency = str(
                source.get("currency")
                or field.get("currency")
                or "PLN"
            )
            agreement = agreements.get(row.agreement_id) or agreements.get(row.training_id) or {}
            signed_file = db.get(SubmissionFile, row.agreement_file_id) if row.agreement_file_id else None
            signed_filename = str(agreement.get("signed_filename") or getattr(signed_file, "filename", "") or "")
            has_agreement = bool(
                row.agreement_id or row.agreement_file_id or row.agreement_generated_at
                or agreement.get("filename") or row.training_id in cancelled_agreement_keys
                or row.status in ACTIVE_STATUSES - {"selected"}
            )
            item = {
                **source, "id": row.training_id, "name": row.training_name_snapshot or source.get("name"),
                "price": row.training_price_snapshot, "price_formatted": format_price_pln(price, currency),
                "currency": currency,
                "status": row.status, "status_label": self.status_label(row.status, row.is_locked),
                "is_locked": bool(row.is_locked or row.status in LOCKING_STATUSES),
                "agreement_id": row.agreement_id,
                "agreement_file_id": row.agreement_file_id,
                "agreement_generated": has_agreement,
                "agreement_status_label": (
                    "Umowa unieważniona" if has_agreement and row.status not in ACTIVE_STATUSES
                    and (row.status == "cancelled" or row.training_id in cancelled_agreement_keys)
                    else self.agreement_stage_label(row.status) if row.status in ACTIVE_STATUSES and has_agreement
                    else "Umowa historyczna" if has_agreement else ""
                ),
                "agreement_downloaded": bool(row.agreement_downloaded_at or row.status in {
                    "agreement_downloaded", "agreement_waiting_for_beneficiary_signature",
                    "agreement_uploaded_by_beneficiary", "agreement_waiting_for_office_signature",
                    "agreement_signed_by_office", "locked",
                }),
                "signed_agreement_uploaded": bool(row.signed_agreement_uploaded_at or row.agreement_file_id or row.is_locked),
                "locked_at": row.locked_at,
                "seat_occupied": bool(row.is_locked or row.status in LOCKING_STATUSES),
                "agreement_filename": str(agreement.get("filename") or ""),
                "signed_agreement_filename": signed_filename,
                "office_signed_agreement_filename": (
                    signed_filename
                    if (str(row.agreement_id or row.training_id), signed_filename) in office_signed_filenames
                    else ""
                ),
                "unselected_at": row.unselected_at,
            }
            if row.status in ACTIVE_STATUSES or row.is_locked:
                items.append(item)
            else:
                history_items.append(item)
        maximum = TrainingCatalogService.financial_limit(field)
        locked_total = sum(
            (
                parse_decimal_price(row.training_price_snapshot) or Decimal("0.00")
                for row in rows
                if row.is_locked or row.status in LOCKING_STATUSES
            ),
            Decimal("0.00"),
        )
        pending_total = sum(
            (parse_decimal_price(row.training_price_snapshot) or Decimal("0.00") for row in rows if row.status in ACTIVE_STATUSES and not row.is_locked and row.status not in LOCKING_STATUSES),
            Decimal("0.00"),
        )
        return {
            "items": items, "history_items": history_items, "limit_total": maximum, "limit_used": locked_total,
            "limit_remaining": max(Decimal("0.00"), maximum - locked_total) if maximum is not None else None,
            "limit_locked": locked_total,
            "limit_pending": pending_total,
            "limit_remaining_after_selection": max(Decimal("0.00"), maximum - locked_total - pending_total) if maximum is not None else None,
        }

    def selection_view(
        self,
        db,
        submission,
        field: Mapping[str, Any],
        availability: Mapping[str, Mapping[str, Any]] | None = None,
        *,
        form=None,
    ) -> dict[str, Any]:
        catalog_service = TrainingCatalogService()
        if form is not None:
            field = self.selection_field(form, {"id": "declaration", "fields": [field]}) or field
        summary = self.summary(db, submission, field)
        rows = {
            row.training_id: row
            for row in db.query(SubmissionTraining)
            .filter(SubmissionTraining.submission_id == submission.id)
            .all()
        }
        catalog = (
            catalog_service.get_trainings_for_field(
                field,
                availability,
                active_only=True,
            )
        )
        catalog_ids = {item["id"] for item in catalog}

        items = []
        version_upgrade = bool((submission.data_json or {}).get("_form_version_upgrade"))
        for item in catalog:
            row = rows.get(item["id"])
            is_selected = bool(row and (row.status in ACTIVE_STATUSES or row.is_locked))
            is_locked = bool(row and (row.is_locked or row.status in LOCKING_STATUSES))
            if is_selected:
                snapshot = self._row_snapshot(row, field)
                item = {**item, **{key: snapshot[key] for key in
                    ("name", "price", "currency", "dates", "location", "locations", "version")}}
                item["price_formatted"] = format_price_pln(item["price"], item["currency"])
            seat_occupied = bool(row and (row.is_locked or row.status in LOCKING_STATUSES))
            occupied = int(item.get("occupied_seats") or 0) + (1 if seat_occupied else 0)
            capacity = item.get("capacity")
            display_available = (
                max(int(capacity) - occupied, 0) if capacity is not None else None
            )
            status = row.status if is_selected else "available"
            items.append(
                {
                    **item,
                    "is_selected": is_selected,
                    "is_locked": is_locked,
                    "selection_preserved": bool(is_selected and (is_locked or not version_upgrade)),
                    "seat_occupied": seat_occupied,
                    "participant_status": status,
                    "participant_status_label": self.status_label(status, is_locked),
                    "display_occupied_seats": occupied,
                    "display_available_seats": display_available,
                    "is_low_availability": (
                        display_available is not None and 0 < display_available <= 5
                    ),
                }
            )
        available_trainings = [item for item in items if item.get("active") and not item["is_locked"]]
        contracted_trainings = [item for item in items if item.get("active") and item["is_locked"]]
        historical_rows = [item for item in summary["items"] if item["id"] not in catalog_ids]
        historical_rows.extend(summary["history_items"])
        historical_trainings = [
            {**item, "active": False, "is_selected": False,
             "selection_preserved": bool(item["is_locked"]),
             "participant_status_label": item["status_label"]}
            for item in historical_rows
        ]
        return {"catalog": items, "available_trainings": available_trainings,
                "contracted_trainings": contracted_trainings, "historical_trainings": historical_trainings,
                "summary": summary}

    @staticmethod
    def status_label(status: str, is_locked: bool = False) -> str:
        if status == "agreement_signed_by_office":
            return PARTICIPANT_STATUS_LABELS[status]
        if is_locked and status not in PARTICIPANT_STATUS_LABELS:
            return PARTICIPANT_STATUS_LABELS["locked"]
        return PARTICIPANT_STATUS_LABELS.get(status, "Dostępne")

    def save(
        self,
        db,
        submission,
        field: Mapping[str, Any],
        selected_ids: list[str],
        availability: Mapping[str, Mapping[str, Any]] | None = None,
        *,
        advance_workflow: bool = True,
    ) -> dict[str, Any]:
        self.synchronize_legacy(db, submission)
        catalog = {
            item["id"]: item
            for item in TrainingCatalogService.get_trainings_for_field(
                field,
                active_only=True,
            )
        }
        selected = {str(item).strip() for item in selected_ids if str(item).strip()}
        rows = {row.training_id: row for row in db.query(SubmissionTraining).filter(SubmissionTraining.submission_id == submission.id).all()}
        reselected = {key for key in selected if key in rows
                      and rows[key].status in RESELECTABLE_STATUSES
                      and not rows[key].is_locked}
        locked = {key for key, row in rows.items() if row.is_locked or row.status in LOCKING_STATUSES}
        historical = {
            key for key, row in rows.items()
            if key not in catalog and (row.status in ACTIVE_STATUSES or row.is_locked)
        }
        version_upgrade = bool((submission.data_json or {}).get("_form_version_upgrade"))
        if selected - set(catalog) - locked - (set() if version_upgrade else historical):
            raise TrainingSelectionError(
                "Wybrano szkolenie, które nie jest już dostępne."
            )
        protected = locked | (set() if version_upgrade else historical)
        selected |= protected
        if field.get("required") and not selected:
            raise TrainingSelectionError("Wybierz co najmniej jedno szkolenie.")
        availability = availability or {}
        previously_selected = {
            key for key, row in rows.items()
            if row.status in ACTIVE_STATUSES or row.is_locked
        }
        unavailable = [
            catalog[key]["name"]
            for key in selected - protected - previously_selected
            if availability.get(key, {}).get("available_seats") == 0
        ]
        if unavailable:
            raise TrainingSelectionError(f"Brak wolnych miejsc dla szkolenia: {unavailable[0]}.")
        group_validation_items = []
        protected_groups: set[str] = set()
        for key in protected:
            training = catalog.get(key)
            group = str((training or {}).get("selection_group") or "").strip()
            normalized_group = group.casefold()
            if training and normalized_group not in protected_groups:
                group_validation_items.append(training)
                if normalized_group:
                    protected_groups.add(normalized_group)
        group_validation_items.extend(
            catalog[key]
            for key in selected - protected
            if key in catalog
        )
        selection_group_error = TrainingCatalogService.selection_group_error(
            group_validation_items
        )
        if selection_group_error:
            raise TrainingSelectionError(selection_group_error)
        total = sum(
            (
                parse_decimal_price(
                    rows[key].training_price_snapshot
                    if key in rows and key not in reselected
                    else catalog[key].get("price")
                )
                or Decimal("0.00")
            )
            for key in selected
        )
        maximum = TrainingCatalogService.financial_limit(field)
        if maximum is not None and total > maximum:
            raise TrainingSelectionError(f"Łączna wartość szkoleń przekracza limit {format_price_pln(maximum, field.get('currency'))}.")
        if reselected:
            # Keep old contracts as evidence, but remove them from the active
            # generation source. The unique participation row is reused.
            try:
                agreements = json.loads(str(submission.training_agreements or "[]"))
            except (TypeError, ValueError):
                agreements = []
            agreements = agreements if isinstance(agreements, list) else []
            archived = []
            active = []
            for agreement in agreements:
                if not isinstance(agreement, dict):
                    active.append(agreement)
                    continue
                nested = agreement.get("training")
                key = str(agreement.get("training_id") or
                          (nested.get("id") if isinstance(nested, Mapping) else "") or
                          agreement.get("id") or "")
                (archived if key in reselected else active).append(agreement)
            if archived:
                db.add(SubmissionWorkflowEvent(
                    submission_id=submission.id,
                    public_submission_id=submission.submission_id,
                    form_slug=submission.form_slug,
                    previous_status=submission.process_status,
                    new_status=submission.process_status,
                    previous_step=submission.workflow_step,
                    new_step=submission.workflow_step,
                    actor_role="participant",
                    source="training_agreement_archived",
                    reason="Poprzednia umowa została zachowana w historii po ponownym wyborze szkolenia.",
                    side_effects={"agreements": archived},
                ))
                submission.training_agreements = json.dumps(active, ensure_ascii=False)
            for file in db.query(SubmissionFile).filter(
                SubmissionFile.submission_id == submission.id,
                SubmissionFile.training_key.in_(reselected),
                SubmissionFile.signed.is_(False),
                SubmissionFile.status == "generated",
            ).all():
                file.status = "superseded"
        now = datetime.now(timezone.utc)
        for training_id, training in catalog.items():
            row = rows.get(training_id)
            if training_id in selected:
                if row is None:
                    row = self._new_row(submission.id, training)
                    db.add(row)
                    rows[training_id] = row
                elif training_id in reselected:
                    row.status, row.unselected_at, row.selected_at = "selected", None, now
                    row.training_snapshot = dict(training)
                    row.training_name_snapshot = str(training.get("name") or training_id)
                    row.training_price_snapshot = str(training.get("price") or "0")
                    row.agreement_id = row.locked_by_event = ""
                    row.agreement_file_id = row.agreement_generated_at = None
                    row.agreement_downloaded_at = row.signed_agreement_uploaded_at = None
                    row.locked_at = None
                    row.is_locked = False
                row.updated_at = now
            elif row is not None and training_id not in protected and row.status in ACTIVE_STATUSES:
                row.status, row.unselected_at, row.updated_at = "unselected", now, now
        if version_upgrade:
            for training_id in historical - protected:
                row = rows[training_id]
                row.status, row.unselected_at, row.updated_at = "unselected", now, now
        db.flush()
        submission.selected_trainings = json.dumps(
            [
                self._row_snapshot(row, field)
                for row in rows.values()
                if row.status in ACTIVE_STATUSES or row.is_locked
            ],
            ensure_ascii=False,
        )
        has_selection = any(
            row.status in ACTIVE_STATUSES or row.is_locked for row in rows.values()
        )
        agreement_required = str(
            getattr(submission, "agreement_required", "") or ""
        ).strip().lower() == "tak"
        if advance_workflow:
            submission.process_status = (
                ProcessStatus.AGREEMENT_READY.value
                if has_selection and agreement_required
                else ProcessStatus.PARTICIPANT_ACCEPTED.value
                if has_selection
                else ProcessStatus.TRAINING_SELECTION_OPEN.value
            )
        if has_app_context():
            current_app.logger.info(
                "training_selection_saved",
                extra={
                    "event": "training_selection_saved",
                    "operation": "training_selection",
                    "submission_pk": submission.id,
                    "selected_count": len(selected),
                },
            )
        return self.summary(db, submission, field)

    def associate_generated_agreements(
        self, db, submission, agreements: list[Mapping[str, Any]], *,
        update_process_status: bool = True,
    ) -> None:
        self.synchronize_legacy(db, submission)
        rows = {
            row.training_id: row
            for row in db.query(SubmissionTraining)
            .filter(SubmissionTraining.submission_id == submission.id)
            .all()
        }
        now = datetime.now(timezone.utc)
        changed = False
        for agreement in agreements:
            training_id = str(
                agreement.get("training_id") or agreement.get("id") or ""
            ).strip()
            row = rows.get(training_id)
            if row is None or row.is_locked or row.status != "selected":
                continue
            row.agreement_id = str(agreement.get("id") or training_id)
            row.status = "agreement_generated"
            row.agreement_generated_at = row.agreement_generated_at or now
            row.updated_at = now
            changed = True
        if changed and update_process_status:
            submission.process_status = ProcessStatus.AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE.value
        db.flush()

    def mark_agreement_downloaded(
        self,
        db,
        submission,
        agreement_key: str,
        *,
        filename: str = "",
    ) -> bool:
        self.synchronize_legacy(db, submission)
        key = str(agreement_key or "").strip()
        wanted_filename = str(filename or "").strip()
        rows = db.query(SubmissionTraining).filter(SubmissionTraining.submission_id == submission.id).all()
        row = next((item for item in rows if key and key in {item.agreement_id, item.training_id}), None)
        if row is None and wanted_filename:
            try:
                agreements = json.loads(str(submission.training_agreements or "[]"))
            except (TypeError, json.JSONDecodeError):
                agreements = []
            agreement = next((item for item in agreements if isinstance(item, Mapping) and str(item.get("filename") or "") == wanted_filename), None)
            if agreement:
                resolved = str(agreement.get("id") or agreement.get("training_id") or "").strip()
                row = next((item for item in rows if resolved in {item.agreement_id, item.training_id}), None)
        if row is None or row.is_locked or row.status in LOCKING_STATUSES:
            return False
        if row.status == "agreement_waiting_for_beneficiary_signature" and row.agreement_downloaded_at:
            return False
        now = datetime.now(timezone.utc)
        previous_status = str(submission.process_status or "")
        previous_step = str(submission.workflow_step or "")
        row.status = "agreement_waiting_for_beneficiary_signature"
        row.agreement_downloaded_at = row.agreement_downloaded_at or now
        row.updated_at = now
        submission.process_status = ProcessStatus.AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE.value
        db.add(SubmissionWorkflowEvent(
            submission_id=submission.id,
            public_submission_id=submission.submission_id,
            form_slug=submission.form_slug,
            previous_status=previous_status,
            new_status=submission.process_status,
            previous_step=previous_step,
            new_step=submission.workflow_step,
            actor_role="participant",
            reason="Umowa została pobrana przez beneficjenta.",
            source="agreement_downloaded_by_beneficiary",
            side_effects={"submission_training_id": row.id, "training_id": row.training_id, "agreement_id": row.agreement_id},
        ))
        db.flush()
        return True

    def require_seats_for_restore(self, db, form, submission) -> None:
        """Refuse to restore an archived submission whose seats are gone. Call under lock_form_seats."""
        self.synchronize_legacy(db, submission)
        rows = db.query(SubmissionTraining).filter(
            SubmissionTraining.submission_id == submission.id,
            or_(SubmissionTraining.is_locked.is_(True), SubmissionTraining.status.in_(LOCKING_STATUSES)),
        ).order_by(SubmissionTraining.id).all()
        full = []
        for row in rows:
            limit = seat_limit(form, row.training_id, row.training_snapshot)
            if limit is not None and occupied_seats(
                db, submission.form_slug, row.training_id, exclude_submission_id=submission.id
            ) >= limit:
                full.append(row.training_name_snapshot or row.training_id)
        if full:
            raise TrainingSelectionError(
                "Nie można przywrócić zgłoszenia, bo brakuje wolnych miejsc na szkoleniach: "
                f"{', '.join(full)}. Zgłoszenie pozostaje w archiwum. "
                "Zwolnij miejsce albo zwiększ limit i spróbuj ponownie."
            )

    def lock_for_agreement(
        self,
        db,
        submission,
        agreement_id: str,
        *,
        agreement_file_id: int | None = None,
    ) -> bool:
        form = lock_form_seats(db, submission.form_slug)
        try:
            agreements = json.loads(str(submission.training_agreements or "[]"))
        except (TypeError, json.JSONDecodeError):
            agreements = []
        agreement = next((item for item in agreements if isinstance(item, dict) and str(item.get("id") or "") == str(agreement_id)), None)
        if not agreement:
            return False
        nested_training = agreement.get("training") if isinstance(agreement.get("training"), dict) else None
        training_id = str(
            (nested_training or {}).get("id")
            or agreement.get("training_id")
            or agreement.get("id")
            or ""
        ).strip()
        if not training_id:
            return False
        training = {**agreement, **(nested_training or {}), "id": training_id}
        row = db.query(SubmissionTraining).populate_existing().filter(
            SubmissionTraining.submission_id == submission.id, SubmissionTraining.training_id == training_id
        ).one_or_none()
        if row is None:
            row = self._new_row(submission.id, training)
            db.add(row)
        elif not row.training_snapshot:
            row.training_snapshot = TrainingCatalogService.build_snapshot(
                training
            )
        if row.status == "removed":
            raise TrainingSelectionError("Uczestnik został usunięty z tego szkolenia. Skontaktuj się z administratorem.")
        if row.is_locked:
            return True
        capacity = seat_limit(form, training_id, row.training_snapshot)
        if capacity is not None:
            occupied = occupied_seats(
                db, submission.form_slug, training_id, exclude_submission_id=submission.id)
            if occupied >= capacity:
                if has_app_context():
                    metrics = current_app.extensions.get("observability_metrics")
                    if metrics is not None:
                        metrics.training_capacity_rejections.inc()
                    current_app.logger.warning(
                        "training_capacity_rejected",
                        extra={"event": "training_capacity_rejected", "operation": "training_capacity_lock"},
                    )
                raise TrainingSelectionError("Brak dostępnych miejsc dla tego szkolenia. Skontaktuj się z administratorem.")
        now = datetime.now(timezone.utc)
        previous_status = str(submission.process_status or "")
        previous_step = str(submission.workflow_step or "")
        row.status, row.is_locked, row.locked_at = "agreement_uploaded_by_beneficiary", True, now
        row.locked_by_event, row.agreement_id, row.updated_at = "agreement_uploaded_by_beneficiary", str(agreement_id), now
        row.agreement_file_id = agreement_file_id
        row.signed_agreement_uploaded_at = now
        from services.documents.document_workflow_service import is_document_step
        definition = (submission.form_version.definition_json if submission.form_version else {}) or {}
        current = submission.workflow_step or submission.workflow_stage
        composite = any(s.get("id") == current and is_document_step(s) for s in definition.get("workflow", {}).get("steps", []))
        if not composite:
            submission.process_status = ProcessStatus.AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE.value
        db.add(SubmissionWorkflowEvent(
            submission_id=submission.id,
            public_submission_id=submission.submission_id,
            form_slug=submission.form_slug,
            previous_status=previous_status,
            new_status=submission.process_status,
            previous_step=previous_step,
            new_step=submission.workflow_step,
            actor_role="participant",
            reason="Podpisana umowa zostaĹ‚a wgrana przez beneficjenta.",
            source="agreement_uploaded_by_beneficiary",
            side_effects={
                "submission_training_id": row.id,
                "training_id": row.training_id,
                "agreement_id": row.agreement_id,
                "agreement_file_id": row.agreement_file_id,
            },
        ))
        db.flush()
        if has_app_context():
            current_app.logger.info(
                "training_seat_locked",
                extra={"event": "training_seat_locked", "operation": "training_capacity_lock", "submission_pk": submission.id},
            )
        return True

    def lock_for_agreement_with_required_audit(
        self,
        db,
        submission,
        agreement_id: str,
        *,
        agreement_file: SubmissionFile,
        verification: Mapping[str, Any],
        submission_updates: Mapping[str, Any],
        operation_token: str,
        audit_log_service,
    ) -> dict:
        """Commit the seat lock and both required audit events as one DB unit."""
        from services.audit_log_service import AuditPendingError

        states = dict(submission.document_states or {})
        if operation_token and states.get("document_operation") != operation_token:
            raise AuditPendingError("Dzierżawa uploadu umowy wygasła lub została przejęta.")
        if not self.lock_for_agreement(
            db,
            submission,
            agreement_id,
            agreement_file_id=agreement_file.id,
        ):
            raise ValueError("Nie znaleziono szkolenia przypisanego do tej umowy.")
        for key in {
            "training_agreements",
            "agreement_signed",
            "agreement_signature_valid",
            "agreement_signed_filename",
        }:
            if key in submission_updates:
                setattr(submission, key, submission_updates[key])
        marker = audit_log_service.stage_pending_events(
            submission,
            submission_id=submission.submission_id,
            form_slug=submission.form_slug,
            events=[
                {
                    "event_type": "SIGNED_DOCUMENT_UPLOADED",
                    "metadata": {
                        "document_id": "training_agreement",
                        "filename": agreement_file.filename,
                    },
                },
                {
                    "event_type": "SIGNATURE_VERIFIED",
                    "metadata": dict(verification or {}),
                },
            ],
            operation_key=f"training-agreement-upload:{agreement_file.id}:{agreement_id}",
            required_permission="can_manage_documents",
            continuation={
                "kind": "training_agreement_signed_upload",
                "agreement_id": str(agreement_id),
                "agreement_file_id": agreement_file.id,
                "document_id": "training_agreement",
                "filename": agreement_file.filename,
                "checksum_sha256": agreement_file.checksum_sha256,
            },
        )
        states.update(
            document_operation="",
            document_operation_key="",
            document_operation_until="0",
        )
        submission.document_states = states
        db.flush()
        return marker

    def finalize_composite_agreement_with_required_audit(
        self,
        db,
        submission,
        agreement_id: str,
        *,
        agreement_file: SubmissionFile,
        verification: Mapping[str, Any],
        submission_updates: Mapping[str, Any],
        operation_token: str,
        audit_log_service,
        step_id: str,
        document_id: str,
        document_state: Mapping[str, Any],
        completed: bool,
    ) -> dict:
        """Atomically persist a composite upload state, seat lock and audit marker."""
        from services.audit_log_service import AuditPendingError

        states = deepcopy(submission.document_states or {})
        if states.get("document_operation") != operation_token:
            raise AuditPendingError("Dzierżawa uploadu umowy wygasła lub została przejęta.")
        if not self.lock_for_agreement(
            db,
            submission,
            agreement_id,
            agreement_file_id=agreement_file.id,
        ):
            raise ValueError("Nie znaleziono szkolenia przypisanego do tej umowy.")
        for key in {
            "training_agreements",
            "agreement_signed",
            "agreement_signature_valid",
            "agreement_signed_filename",
        }:
            if key in submission_updates:
                setattr(submission, key, submission_updates[key])
        states.setdefault("workflow_documents", {})[step_id] = deepcopy(dict(document_state))
        states.update(
            document_operation="",
            document_operation_key="",
            document_operation_until="0",
        )
        submission.document_states = states
        internal_event = "DOCUMENT_STEP_COMPLETED" if completed else "DOCUMENT_GROUP_FILE_ACCEPTED"
        db.add(SubmissionWorkflowEvent(
            submission_id=submission.id,
            public_submission_id=submission.submission_id,
            form_slug=submission.form_slug,
            previous_status=submission.process_status,
            new_status=submission.process_status,
            previous_step=step_id,
            new_step=step_id,
            actor_role="participant",
            reason=internal_event,
            source=internal_event,
            side_effects={
                "document_id": str(document_id),
                "training_key": str(agreement_id),
                "agreement_file_id": agreement_file.id,
            },
        ))
        marker = audit_log_service.stage_pending_events(
            submission,
            submission_id=submission.submission_id,
            form_slug=submission.form_slug,
            events=[
                {
                    "event_type": "SIGNED_DOCUMENT_UPLOADED",
                    "metadata": {
                        "document_id": str(document_id),
                        "filename": agreement_file.filename,
                    },
                },
                {
                    "event_type": "SIGNATURE_VERIFIED",
                    "metadata": dict(verification or {}),
                },
            ],
            operation_key=f"composite-training-agreement-upload:{agreement_file.id}:{agreement_id}",
            required_permission="can_manage_documents",
            continuation={
                "kind": "composite_training_agreement_signed_upload",
                "agreement_id": str(agreement_id),
                "agreement_file_id": agreement_file.id,
                "document_id": str(document_id),
                "filename": agreement_file.filename,
                "checksum_sha256": agreement_file.checksum_sha256,
                "step_id": str(step_id),
                "completed": bool(completed),
            },
        )
        db.flush()
        return marker

    def finalize_composite_office_agreement_with_required_audit(
        self,
        db,
        submission,
        agreement_id: str,
        *,
        agreement_file: SubmissionFile,
        verification: Mapping[str, Any],
        operation_token: str,
        audit_log_service,
        step_id: str,
        document_id: str,
        document_state: Mapping[str, Any],
        completed: bool,
        actor: Mapping[str, Any],
    ) -> dict:
        """Atomically persist an office countersignature and its required audit."""
        from services.audit_log_service import AuditPendingError

        states = deepcopy(submission.document_states or {})
        if states.get("document_operation") != operation_token:
            raise AuditPendingError("Dzierżawa uploadu umowy wygasła lub została przejęta.")
        if not self.lock_for_agreement(
            db,
            submission,
            agreement_id,
            agreement_file_id=agreement_file.id,
        ):
            raise ValueError("Nie znaleziono szkolenia przypisanego do tej umowy.")
        training = db.query(SubmissionTraining).filter(
            SubmissionTraining.submission_id == submission.id,
            SubmissionTraining.agreement_id == str(agreement_id),
        ).one_or_none()
        if training is None:
            raise ValueError("Nie znaleziono szkolenia przypisanego do tej umowy.")
        training.status = "agreement_signed_by_office"
        training.updated_at = datetime.now(timezone.utc)
        states.setdefault("workflow_documents", {})[step_id] = deepcopy(dict(document_state))
        states.update(
            document_operation="",
            document_operation_key="",
            document_operation_until="0",
        )
        submission.document_states = states
        actor_id = actor.get("id")
        actor_email = str(actor.get("email") or "")
        internal_event = "DOCUMENT_STEP_COMPLETED" if completed else "DOCUMENT_GROUP_FILE_ACCEPTED"
        db.add(SubmissionWorkflowEvent(
            submission_id=submission.id,
            public_submission_id=submission.submission_id,
            form_slug=submission.form_slug,
            previous_status=submission.process_status,
            new_status=submission.process_status,
            previous_step=step_id,
            new_step=step_id,
            actor_id=actor_id,
            actor_email=actor_email,
            actor_role="office",
            reason=internal_event,
            source=internal_event,
            side_effects={
                "document_id": str(document_id),
                "training_key": str(agreement_id),
                "office_file_id": agreement_file.id,
            },
        ))
        actor_name = actor_email or "office"
        actor_metadata = {
            "signature_role": "office",
            "actor_id": actor_id,
            "actor_email": actor_email,
        }
        marker = audit_log_service.stage_pending_events(
            submission,
            submission_id=submission.submission_id,
            form_slug=submission.form_slug,
            events=[
                {
                    "event_type": "SIGNED_DOCUMENT_UPLOADED",
                    "actor": actor_name,
                    "metadata": {
                        **actor_metadata,
                        "document_id": str(document_id),
                        "filename": agreement_file.filename,
                    },
                },
                {
                    "event_type": "SIGNATURE_VERIFIED",
                    "actor": actor_name,
                    "metadata": {
                        **dict(verification or {}),
                        **actor_metadata,
                    },
                },
            ],
            operation_key=f"composite-office-agreement-upload:{agreement_file.id}:{agreement_id}",
            required_permission="can_make_decision",
            continuation={
                "kind": "composite_office_agreement_signed_upload",
                "agreement_id": str(agreement_id),
                "agreement_file_id": agreement_file.id,
                "document_id": str(document_id),
                "filename": agreement_file.filename,
                "checksum_sha256": agreement_file.checksum_sha256,
                "step_id": str(step_id),
                "completed": bool(completed),
                "dispatch_document_notification": False,
            },
        )
        db.flush()
        return marker

    @staticmethod
    def _new_row(submission_id: int, training: Mapping[str, Any]) -> SubmissionTraining:
        now = datetime.now(timezone.utc)
        snapshot = TrainingCatalogService.build_snapshot(training)
        return SubmissionTraining(
            submission_id=submission_id,
            training_id=str(snapshot.get("id") or training.get("training_id") or ""),
            training_name_snapshot=str(snapshot.get("name") or training.get("training_name") or ""),
            training_price_snapshot=str(snapshot.get("price") or training.get("training_price") or "0.00"),
            training_snapshot=snapshot,
            status="selected", selected_at=now, created_at=now, updated_at=now,
        )

    @staticmethod
    def _row_snapshot(
        row: SubmissionTraining,
        field: Mapping[str, Any],
    ) -> dict:
        snapshot = dict(row.training_snapshot or {})
        return {
            **snapshot,
            "id": row.training_id,
            "name": row.training_name_snapshot
            or snapshot.get("name")
            or row.training_id,
            "price": row.training_price_snapshot,
            "currency": str(
                snapshot.get("currency")
                or field.get("currency")
                or "PLN"
            ),
            "dates": list(snapshot.get("dates") or []),
            "location": str(snapshot.get("location") or ""),
            "locations": list(snapshot.get("locations") or []),
            "version": TrainingCatalogService._version(snapshot),
        }
