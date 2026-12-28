from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from services.form_submission_mapper import (
    FORM_SUBMISSION_COLUMNS,
    build_submission_from_form,
    serialize_value_for_app,
)

logger = logging.getLogger(__name__)


class SubmissionRepository:
    supports_file_metadata = False

    def create(self, submission: dict) -> str:
        raise NotImplementedError

    def get_by_id(self, submission_id: str) -> dict | None:
        raise NotImplementedError

    def update(self, submission_id: str, updates: dict) -> bool:
        raise NotImplementedError

    def list_by_form(self, form_slug: str) -> list[dict]:
        raise NotImplementedError

    def find_by_pdf(self, form_slug: str, filename: str) -> dict | None:
        raise NotImplementedError

    def record_file(self, submission_id: str, metadata: dict) -> bool:
        return False

    def get_file_metadata(self, submission_id: str, filename: str, signed: bool | None = None) -> dict | None:
        return None

    def list_submission_files(self, submission_id: str) -> list[dict]:
        return []

    def get_submission_file_for_document(
        self,
        submission_id: str,
        *,
        document_type: str,
        filename: str = "",
        training_key: str = "",
    ) -> dict | None:
        return None

    def get_document_by_type(self, submission_id: str, document_type: str) -> dict | None:
        return None

    def list_workflow_events(self, submission_id: str) -> list[dict]:
        return []

    def get_latest_submission_decision(self, submission_id: str) -> dict | None:
        return None

    def list_submission_decisions(self, submission_id: str) -> list[dict]:
        return []

    def record_workflow_event(self, submission_id: str, event: dict) -> bool:
        return False

    def record_workflow_event_once(
        self,
        submission_id: str,
        event: dict,
        *,
        idempotency_key: str,
    ) -> bool:
        for existing in self.list_workflow_events(submission_id):
            side_effects = existing.get("side_effects") or {}
            if isinstance(side_effects, dict) and str(side_effects.get("idempotency_key") or "") == idempotency_key:
                return True
        return self.record_workflow_event(
            submission_id,
            {
                **event,
                "side_effects": {
                    **dict(event.get("side_effects") or {}),
                    "idempotency_key": idempotency_key,
                },
            },
        )

    def record_decision(self, submission_id: str, decision: dict) -> bool:
        return False


class CsvSubmissionRepository(SubmissionRepository):
    """Repository adapter for the current CSV/Nextcloud storage implementation."""

    def __init__(self, storage: Any, form_slugs: list[str] | None = None) -> None:
        self.storage = storage
        self.form_slugs = form_slugs or []

    def create(self, submission: dict) -> str:
        form_slug = str(submission.get("form_slug") or "").strip()
        submission_id = str(submission.get("submission_id") or "").strip()
        if not form_slug:
            raise ValueError("submission.form_slug is required")
        if not submission_id:
            raise ValueError("submission.submission_id is required")
        self.storage.append_csv_row(form_slug, submission)
        if form_slug not in self.form_slugs:
            self.form_slugs.append(form_slug)
        return submission_id

    def get_by_id(self, submission_id: str) -> dict | None:
        wanted = str(submission_id or "").strip()
        if not wanted:
            return None
        for slug in self.form_slugs:
            for row in self.list_by_form(slug):
                if str(row.get("submission_id") or "").strip() == wanted:
                    row = dict(row)
                    row.setdefault("form_slug", slug)
                    return row
        return None

    def update(self, submission_id: str, updates: dict) -> bool:
        existing = self.get_by_id(submission_id)
        if not existing:
            return False
        form_slug = str(existing.get("form_slug") or "").strip()
        return bool(self.storage.update_csv_row_by_submission_id(form_slug, submission_id, updates))

    def mutate(self, submission_id: str, change) -> bool:
        """Update a row with what ``change(row)`` returns (None: nothing), atomically if the storage can."""
        existing = self.get_by_id(submission_id)
        if not existing:
            return False
        form_slug = str(existing.get("form_slug") or "").strip()
        atomic = getattr(self.storage, "mutate_csv_row", None)
        if callable(atomic):
            return bool(atomic(form_slug, str(submission_id).strip(), change))
        updates = change(existing)
        return updates is not None and bool(
            self.storage.update_csv_row_by_submission_id(form_slug, submission_id, updates))

    def list_by_form(self, form_slug: str) -> list[dict]:
        rows = self.storage.read_csv_rows(form_slug)
        normalized = []
        for row in rows:
            row = dict(row)
            row.setdefault("form_slug", form_slug)
            normalized.append(row)
        return normalized

    def find_by_pdf(self, form_slug: str, filename: str) -> dict | None:
        wanted = Path(filename).name
        for row in self.list_by_form(form_slug):
            known_filenames = {
                row.get("pdf_filename", ""),
                row.get("signed_pdf_filename", ""),
                row.get("declaration_filename", ""),
                row.get("declaration_signed_filename", ""),
                row.get("agreement_filename", ""),
                row.get("agreement_signed_filename", ""),
            }
            for agreement in self._parse_json_list(row.get("training_agreements")):
                known_filenames.add(agreement.get("filename", ""))
                known_filenames.add(agreement.get("signed_filename", ""))
            if wanted in known_filenames:
                return row
        return None

    def _parse_json_list(self, value: str | list | None) -> list[dict]:
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        raw = str(value or "").strip()
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(parsed, list):
            return []
        return [item for item in parsed if isinstance(item, dict)]


class PostgresSubmissionRepository(SubmissionRepository):
    """Repository adapter for PostgreSQL-backed form_submissions."""

    supports_file_metadata = True

    def __init__(self, database_url: str, session_factory=None, create_schema: bool = False) -> None:
        if session_factory is None:
            from database import create_engine, create_session_factory

            session_factory = create_session_factory(database_url)
            if create_schema:
                from models import Base

                Base.metadata.create_all(bind=create_engine(database_url))

        self.session_factory = session_factory

    def create(self, submission: dict, *, access_token_record=None) -> str:
        """Insert the submission and, in the same transaction, its first link token (SEC-021)."""
        from models import FormSubmission

        mapped, meta = build_submission_from_form(submission, include_metadata=True)
        values = self._model_values(mapped)

        with self.session_factory() as session:
            model = FormSubmission(**values)
            session.add(model)
            if access_token_record is not None:
                session.flush()
                access_token_record.submission_id = model.id
                session.add(access_token_record)
            session.commit()
            session.refresh(model)

        submission["id"] = model.id
        logger.info(
            "Zapisano zgloszenie %s przez SQLAlchemy. Pola zapisane: %s. Pola pominiete: %s.",
            model.submission_id,
            ", ".join(meta["saved_fields"]),
            ", ".join(meta["skipped_fields"]) or "-",
        )
        return model.submission_id

    def get_by_id(self, submission_id: str) -> dict | None:
        from sqlalchemy import select
        from models import FormSubmission

        wanted = str(submission_id or "").strip()
        if not wanted:
            return None

        with self.session_factory() as session:
            model = session.execute(
                select(FormSubmission).where(FormSubmission.submission_id == wanted)
            ).scalar_one_or_none()
            return self._to_dict(model) if model else None

    def update(self, submission_id: str, updates: dict) -> bool:
        from sqlalchemy import select
        from models import FormSubmission

        wanted = str(submission_id or "").strip()
        if not wanted:
            return False

        mapped, meta = build_submission_from_form(updates, include_metadata=True)
        saved_columns = {
            item.rsplit("->", 1)[1]
            for item in meta["saved_fields"]
            if "->" in item
        }
        values = {
            key: mapped[key]
            for key in saved_columns
            if key in mapped and key in FORM_SUBMISSION_COLUMNS and key != "id"
        }

        with self.session_factory() as session:
            model = session.execute(
                select(FormSubmission).where(FormSubmission.submission_id == wanted)
            ).scalar_one_or_none()
            if not model:
                return False
            for key, value in values.items():
                setattr(model, key, value)
            session.commit()

        logger.info(
            "Zaktualizowano zgloszenie %s w PostgreSQL. Pola zapisane: %s. Pola pominiete: %s.",
            wanted,
            ", ".join(meta["saved_fields"]),
            ", ".join(meta["skipped_fields"]) or "-",
        )
        return True

    def apply_workflow_transition_with_audit(
        self,
        submission_id: str,
        updates: dict,
        event: dict,
        marker: dict,
        *,
        expected_step: str | None = None,
        replaces_audit_operation_id: str = "",
    ) -> bool:
        """Commit workflow state, its DB event and the required-audit marker atomically."""
        from sqlalchemy import select
        from models import FormSubmission, SubmissionWorkflowEvent
        from services.audit_log_service import AUDIT_PENDING_KEY, AuditPendingError

        wanted = str(submission_id or "").strip()
        if not wanted:
            return False
        mapped, meta = build_submission_from_form(updates, include_metadata=True)
        saved_columns = {
            item.rsplit("->", 1)[1]
            for item in meta["saved_fields"]
            if "->" in item
        }
        values = {
            key: mapped[key]
            for key in saved_columns
            if key in mapped and key in FORM_SUBMISSION_COLUMNS and key not in {"id", "data_json"}
        }

        with self.session_factory() as session:
            submission = session.execute(
                select(FormSubmission)
                .where(FormSubmission.submission_id == wanted)
                .with_for_update()
            ).scalar_one_or_none()
            if submission is None:
                return False
            prior_marker = dict((submission.data_json or {}).get(AUDIT_PENDING_KEY) or {})
            can_replace_marker = bool(
                prior_marker.get("audit_complete")
                and str(prior_marker.get("operation_id") or "")
                == str(replaces_audit_operation_id or "")
            )
            if prior_marker and not can_replace_marker:
                raise AuditPendingError(
                    "Poprzednia operacja oczekuje na zapis obowiązkowego audytu."
                )
            if expected_step is not None:
                current_step = str(submission.workflow_step or submission.workflow_stage or "")
                if current_step != str(expected_step):
                    return False
            from services.submission_decision_service import ConditionalApproval
            from services.decision_definition_service import DecisionDefinitionService
            negative = bool(event.get("decision_code") and DecisionDefinitionService().resolve(
                submission, event["decision_code"], scope="submission",
            ).get("semantic_category") == "negative") if ConditionalApproval.active(submission) else False
            closed_condition = None if negative else ConditionalApproval.check(
                session, submission, target_step=updates.get("workflow_step"), settle=True)
            if not negative and ConditionalApproval.active(submission):
                from services.workflow_state_service import final_outcome_for_status, FinalOutcome
                from services.form_version_service import FormVersionError
                if final_outcome_for_status(updates.get("process_status")) != FinalOutcome.ACTIVE:
                    raise FormVersionError("Przed zakończeniem sprawy uzupełnij wymagane dane.")
            if closed_condition:
                for entry in marker.get("events") or [marker["event"]]:
                    entry["metadata"] = {**entry.get("metadata", {}), "conditional_approval_resolved": closed_condition}
            for key, value in values.items():
                setattr(submission, key, value)
            submission.data_json = {
                **dict(submission.data_json or {}),
                AUDIT_PENDING_KEY: dict(marker),
            }
            session.add(
                SubmissionWorkflowEvent(
                    submission_id=submission.id,
                    public_submission_id=submission.submission_id,
                    form_slug=submission.form_slug,
                    previous_status=str(event.get("previous_status") or ""),
                    new_status=str(event.get("new_status") or ""),
                    previous_step=str(event.get("previous_step") or ""),
                    new_step=str(event.get("new_step") or ""),
                    actor_id=event.get("actor_id"),
                    actor_email=str(event.get("actor_email") or ""),
                    actor_role=str(event.get("actor_role") or "system"),
                    reason=str(event.get("reason") or ""),
                    decision_code=str(event.get("decision_code") or ""),
                    user_message=str(event.get("user_message") or ""),
                    side_effects=dict(event.get("side_effects") or {}),
                    source=str(event.get("source") or "workflow_transition_to"),
                )
            )
            session.commit()
        return True

    def clear_required_audit(self, submission_id: str, operation_id: str) -> bool:
        from sqlalchemy import select
        from models import FormSubmission
        from services.audit_log_service import AUDIT_PENDING_KEY, AuditPendingError

        wanted = str(submission_id or "").strip()
        with self.session_factory() as session:
            submission = session.execute(
                select(FormSubmission)
                .where(FormSubmission.submission_id == wanted)
                .with_for_update()
            ).scalar_one_or_none()
            if submission is None:
                return False
            data = dict(submission.data_json or {})
            marker = data.get(AUDIT_PENDING_KEY) or {}
            if not marker:
                return True
            if str(marker.get("operation_id") or "") != str(operation_id or ""):
                raise AuditPendingError("Marker audytu zmienił się podczas operacji.")
            data.pop(AUDIT_PENDING_KEY, None)
            submission.data_json = data
            session.commit()
        return True

    def mark_required_audit_complete(self, submission_id: str, operation_id: str) -> bool:
        from sqlalchemy import select
        from models import FormSubmission
        from services.audit_log_service import AUDIT_PENDING_KEY, AuditPendingError

        with self.session_factory() as session:
            submission = session.execute(
                select(FormSubmission)
                .where(FormSubmission.submission_id == str(submission_id or "").strip())
                .with_for_update()
            ).scalar_one_or_none()
            if submission is None:
                return False
            data = dict(submission.data_json or {})
            marker = dict(data.get(AUDIT_PENDING_KEY) or {})
            if str(marker.get("operation_id") or "") != str(operation_id or ""):
                raise AuditPendingError("Marker audytu zmienił się podczas operacji.")
            marker["audit_complete"] = True
            data[AUDIT_PENDING_KEY] = marker
            submission.data_json = data
            session.commit()
        return True

    def claim_document_operation(
        self, submission_id: str, step_id: str, token: str, *,
        replaces_audit_operation_id: str = "",
    ) -> bool:
        """A durable lease serializes document operations across workers without holding PDF I/O locks."""
        import time
        from sqlalchemy import select, update, or_
        from models import FormSubmission
        from services.audit_log_service import pending_audit_state
        from services.observability import declaration_trace, safe_diagnostic_code, safe_identifier_hash

        def denied(reason_code: str) -> bool:
            diagnostic = declaration_trace()
            if diagnostic:
                diagnostic.reason_code = reason_code.upper()
            logger.warning("document_operation_claim_denied", extra={
                "event": "document_operation_claim_denied",
                "operation": "document_operation_claim",
                "submission_ref": safe_identifier_hash(submission_id),
                "workflow_step": safe_diagnostic_code(step_id),
                "reason_code": reason_code,
                "stage": "claim",
            })
            return False
        with self.session_factory() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            model = db.execute(
                select(FormSubmission)
                .where(FormSubmission.submission_id == submission_id)
                .with_for_update()
            ).scalar_one_or_none()
            if not model:
                return denied("submission_not_found")
            if (model.workflow_step or model.workflow_stage) != step_id:
                return denied("workflow_step_mismatch")
            from services.submission_decision_service import ConditionalApproval
            if ConditionalApproval.active(model):
                return denied("conditional_approval_active")
            marker = pending_audit_state(model)
            continuation = marker.get("continuation") if marker else None
            kind = continuation.get("kind") if isinstance(continuation, dict) else None
            target_matches = isinstance(continuation, dict) and continuation.get("new_step") == step_id
            if isinstance(continuation, dict) and "new_step" not in continuation and marker.get("audit_complete") is True:
                # Older completed markers did not snapshot the destination step.
                # Reconstruct it only from a persisted decision tied to this submission.
                audit_event = marker.get("event") or {}
                if audit_event.get("event_type") == "WORKFLOW_STATUS_CHANGED":
                    if kind == "officer_decision":
                        from models import SubmissionDecision
                        saved = db.execute(select(SubmissionDecision).where(
                            SubmissionDecision.submission_id == model.id,
                        ).order_by(SubmissionDecision.id.desc())).scalars().first()
                        target_matches = bool(
                            saved and saved.target_step == step_id
                            and saved.workflow_step == continuation.get("source_step")
                            and saved.decision == model.officer_decision
                            and saved.previous_status == audit_event.get("old_value")
                            and saved.target_status == audit_event.get("new_value")
                        )
                    elif kind == "repeatable_item_decision":
                        from uuid import NAMESPACE_URL, uuid5
                        from models import RepeatableGroupItemDecision
                        decision_id = str(continuation.get("decision_id") or "")
                        saved = db.get(RepeatableGroupItemDecision, int(decision_id)) if decision_id.isdigit() else None
                        expected_id = str(uuid5(NAMESPACE_URL,
                            f"required-audit-operation:{submission_id}:WORKFLOW_STATUS_CHANGED:"
                            f"repeatable-item-decision:{continuation.get('decision_id')}:{step_id}"))
                        target_matches = bool(
                            saved and saved.submission_id == model.id
                            and saved.group_key == continuation.get("group_key")
                            and marker.get("operation_id") == expected_id
                            and model.process_status == audit_event.get("new_value")
                        )
            allowed_handoff = bool(
                replaces_audit_operation_id
                and marker.get("audit_complete") is True
                and str(marker.get("operation_id") or "") == replaces_audit_operation_id
                and isinstance(continuation, dict)
                and kind in {"workflow_transition", "officer_decision", "repeatable_item_decision"}
                and target_matches
            )
            if marker and not allowed_handoff:
                return denied("audit_pending" if not marker.get("audit_complete") else "audit_handoff_invalid")
            if replaces_audit_operation_id and not marker:
                return denied("audit_handoff_invalid")
            states = dict(model.document_states or {})
            prior = states.get("document_operation", "")
            if prior and float(states.get("document_operation_until") or 0) > time.time():
                return denied("document_operation_locked")
            states.update(document_operation=token, document_operation_until=str(time.time() + 900))
            operation = FormSubmission.document_states["document_operation"].as_string()
            result = db.execute(update(FormSubmission).where(
                FormSubmission.id == model.id,
                FormSubmission.workflow_stage == model.workflow_stage,
                FormSubmission.workflow_step == model.workflow_step,
                operation == prior if prior else or_(operation.is_(None), operation == ""),
            ).values(document_states=states).execution_options(synchronize_session=False))
            db.commit()
            if result.rowcount != 1:
                return denied("concurrent_update_conflict")
            return True

    def claim_submission_document_operation(
        self,
        submission_id: str,
        operation_key: str,
        token: str,
        *,
        lease_seconds: int = 900,
    ) -> bool:
        """Serialize a document operation that is not tied to one workflow step."""
        import time
        from sqlalchemy import select
        from models import FormSubmission
        from services.audit_log_service import pending_audit_state

        with self.session_factory() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            model = db.execute(
                select(FormSubmission)
                .where(FormSubmission.submission_id == submission_id)
                .with_for_update()
            ).scalar_one_or_none()
            if model is None or pending_audit_state(model):
                return False
            from services.submission_decision_service import ConditionalApproval
            if ConditionalApproval.active(model):
                return False
            states = dict(model.document_states or {})
            if (
                states.get("document_operation")
                and float(states.get("document_operation_until") or 0) > time.time()
            ):
                return False
            states.update(
                document_operation=token,
                document_operation_key=str(operation_key or ""),
                document_operation_until=str(time.time() + max(1, int(lease_seconds))),
            )
            model.document_states = states
            db.commit()
            return True

    def update_if_workflow_step(self, submission_id, expected_step, updates):
        """Compare-and-set protects action completion from two concurrent callers."""
        from sqlalchemy import update, or_, and_
        from models import FormSubmission
        mapped, meta = build_submission_from_form(updates, include_metadata=True)
        columns = {item.rsplit("->", 1)[1] for item in meta["saved_fields"] if "->" in item}
        values = {key: mapped[key] for key in columns if key in mapped and key in FORM_SUBMISSION_COLUMNS and key != "id"}
        with self.session_factory() as db:
            result = db.execute(update(FormSubmission).where(FormSubmission.submission_id == submission_id,
                or_(FormSubmission.workflow_step == expected_step,
                    and_(or_(FormSubmission.workflow_step.is_(None), FormSubmission.workflow_step == ""), FormSubmission.workflow_stage == expected_step)),
            ).values(**values))
            db.commit()
            return result.rowcount == 1

    def save_document_step(self, submission_id, step_id, state, token, event, actor="system", *, field_values=None):
        from copy import deepcopy
        from sqlalchemy import select, update
        from models import FormSubmission, SubmissionWorkflowEvent
        with self.session_factory() as db:
            model = db.execute(select(FormSubmission).where(FormSubmission.submission_id == submission_id)).scalar_one_or_none()
            if not model or (model.workflow_step or model.workflow_stage) != step_id:
                return False
            states = deepcopy(model.document_states or {})
            states.setdefault("workflow_documents", {})[step_id] = deepcopy(state)
            values = {"document_states": states}
            if field_values is not None:
                values["data_json"] = {**(model.data_json or {}), **deepcopy(field_values)}
            result = db.execute(update(FormSubmission).where(FormSubmission.id == model.id,
                FormSubmission.workflow_stage == model.workflow_stage, FormSubmission.workflow_step == model.workflow_step,
                FormSubmission.document_states["document_operation"].as_string() == token,
            ).values(**values).execution_options(synchronize_session=False))
            if result.rowcount != 1:
                db.rollback()
                return False
            db.add(SubmissionWorkflowEvent(submission_id=model.id, public_submission_id=submission_id, form_slug=model.form_slug,
                previous_step=step_id, new_step=step_id, previous_status=model.process_status, new_status=model.process_status,
                source=event, reason=event, actor_role=actor,
                side_effects={"document_id": state.get("document_id"), "substate": state.get("substate")}))
            db.commit()
            return True

    def release_document_operation(self, submission_id, token):
        from sqlalchemy import select, update
        from models import FormSubmission
        with self.session_factory() as db:
            model = db.execute(select(FormSubmission).where(FormSubmission.submission_id == submission_id)).scalar_one_or_none()
            if not model:
                return
            states = dict(model.document_states or {})
            states.update(
                document_operation="",
                document_operation_key="",
                document_operation_until="0",
            )
            updated = db.execute(
                update(FormSubmission).where(
                    FormSubmission.id == model.id,
                    FormSubmission.document_states["document_operation"].as_string() == token,
                ).values(document_states=states).execution_options(
                    synchronize_session=False
                )
            )
            db.commit()

            if updated.rowcount != 1:
                logger.warning(
                    "document_operation_release_failed",
                    extra={
                        "event": "document_operation_release_failed",
                        "operation": "document_operation_release",
                        "reason_code": "TOKEN_MISMATCH_OR_MISSING",
                    },
                )

    def list_by_form(self, form_slug: str) -> list[dict]:
        from sqlalchemy import select
        from models import FormSubmission, SubmissionTraining

        with self.session_factory() as session:
            rows = session.execute(
                select(FormSubmission)
                .where(FormSubmission.form_slug == form_slug)
                .order_by(FormSubmission.created_at.desc())
            ).scalars().all()
            training_rows = session.execute(
                select(SubmissionTraining)
                .join(FormSubmission, FormSubmission.id == SubmissionTraining.submission_id)
                .where(FormSubmission.form_slug == form_slug)
            ).scalars().all()
            by_submission: dict[int, list[dict]] = {}
            for training in training_rows:
                by_submission.setdefault(training.submission_id, []).append({
                    "training_id": training.training_id,
                    "status": training.status,
                    "is_locked": bool(training.is_locked),
                })
            result = []
            for row in rows:
                item = self._to_dict(row)
                item["_submission_trainings"] = by_submission.get(row.id, [])
                result.append(item)
            return result

    def find_by_pdf(self, form_slug: str, filename: str) -> dict | None:
        from sqlalchemy import or_, select
        from models import FormSubmission, SubmissionFile

        wanted = Path(filename).name
        with self.session_factory() as session:
            file_row = session.execute(
                select(SubmissionFile)
                .where(SubmissionFile.form_slug == form_slug)
                .where(SubmissionFile.filename == wanted)
                .order_by(SubmissionFile.id.desc())
            ).scalars().first()
            if file_row:
                return self.get_by_id(file_row.public_submission_id)

            model = session.execute(
                select(FormSubmission)
                .where(FormSubmission.form_slug == form_slug)
                .where(
                    or_(
                        FormSubmission.pdf_filename == wanted,
                        FormSubmission.signed_pdf_filename == wanted,
                        FormSubmission.declaration_filename == wanted,
                        FormSubmission.declaration_signed_filename == wanted,
                        FormSubmission.agreement_filename == wanted,
                        FormSubmission.agreement_signed_filename == wanted,
                    )
                )
            ).scalar_one_or_none()
            if model:
                return self._to_dict(model)

            legacy_rows = session.execute(
                select(FormSubmission).where(FormSubmission.form_slug == form_slug)
            ).scalars().all()
            for legacy_row in legacy_rows:
                try:
                    agreements = json.loads(str(legacy_row.training_agreements or ""))
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(agreements, list):
                    continue
                known_filenames = {
                    str(agreement.get(key) or "")
                    for agreement in agreements
                    if isinstance(agreement, dict)
                    for key in ("filename", "signed_filename")
                }
                if wanted in known_filenames:
                    logger.warning(
                        "Legacy training_agreements filename lookup public_submission_id=%s filename=%s.",
                        legacy_row.submission_id,
                        wanted,
                    )
                    return self._to_dict(legacy_row)
            return None

    def record_file(self, submission_id: str, metadata: dict) -> bool:
        from sqlalchemy import select
        from models import FormSubmission, SubmissionFile

        wanted = str(submission_id or "").strip()
        if not wanted:
            return False

        with self.session_factory() as session:
            submission = session.execute(
                select(FormSubmission).where(FormSubmission.submission_id == wanted)
            ).scalar_one_or_none()
            if not submission:
                return False

            if metadata.get("status") == "superseded" and metadata.get("id") is not None:
                existing = session.execute(
                    select(SubmissionFile)
                    .where(SubmissionFile.id == metadata["id"])
                    .where(SubmissionFile.submission_id == submission.id)
                    .where(SubmissionFile.filename == str(metadata.get("filename") or ""))
                    .where(SubmissionFile.document_id == str(metadata.get("document_id") or ""))
                    .with_for_update()
                ).scalar_one_or_none()

                if existing is None:
                    return False

                existing.status = "superseded"
                session.commit()
                logger.info(
                    "SubmissionFile superseded public_submission_id=%s file_id=%s",
                    wanted,
                    metadata["id"],
                )
                return True

            matches = session.execute(
                select(SubmissionFile)
                .where(SubmissionFile.submission_id == submission.id)
                .where(SubmissionFile.filename == str(metadata.get("filename") or ""))
                .where(SubmissionFile.document_id == str(metadata.get("document_id") or ""))
                .where(SubmissionFile.document_type == str(metadata.get("document_type") or ""))
                .where(SubmissionFile.workflow_step_at_upload == str(metadata.get("workflow_step_at_upload") or ""))
                .where(SubmissionFile.training_key == str(metadata.get("training_key") or ""))
                .where(SubmissionFile.uploaded_by_source == str(metadata.get("uploaded_by_source") or ""))
                .where(SubmissionFile.storage_path == str(metadata.get("storage_path") or ""))
                .where(SubmissionFile.checksum_sha256 == str(metadata.get("checksum_sha256") or ""))
                .where(SubmissionFile.status == str(metadata.get("status") or "uploaded"))
                .where(SubmissionFile.signed == bool(metadata.get("signed", False)))
            ).scalars().all()
            if len(matches) > 1:
                logger.error("Ambiguous SubmissionFile metadata for public_submission_id=%s", wanted)
                return False
            existing = matches[0] if matches else None
            file_row = existing or SubmissionFile(
                submission_id=submission.id,
                public_submission_id=submission.submission_id,
                form_slug=submission.form_slug,
                filename=str(metadata.get("filename") or ""),
                storage_path=str(metadata.get("storage_path") or ""),
            )
            file_row.document_id = str(metadata.get("document_id") or "")
            file_row.document_type = str(metadata.get("document_type") or "")
            file_row.storage_path = str(metadata.get("storage_path") or "")
            file_row.mime_type = str(metadata.get("mime_type") or "application/pdf")
            file_row.size_bytes = metadata.get("size_bytes")
            file_row.signed = bool(metadata.get("signed", False))
            file_row.checksum_sha256 = str(metadata.get("checksum_sha256") or "")
            file_row.status = str(metadata.get("status") or "uploaded")
            file_row.original_filename = str(metadata.get("original_filename") or "")
            file_row.signature_status = str(metadata.get("signature_status") or "")
            file_row.signature_validation_result = metadata.get("signature_validation_result") or {}
            file_row.agreement_number = str(metadata.get("agreement_number") or "")
            file_row.training_key = str(metadata.get("training_key") or "")
            file_row.field_key = str(metadata.get("field_key") or "")
            file_row.attachment_version = metadata.get("attachment_version")
            file_row.category = str(metadata.get("category") or "")
            file_row.uploaded_by_source = str(metadata.get("uploaded_by_source") or "")
            file_row.workflow_step_at_upload = str(metadata.get("workflow_step_at_upload") or "")
            file_row.antivirus_status = str(metadata.get("antivirus_status") or "not_configured")
            file_row.rejection_reason = str(metadata.get("rejection_reason") or "")
            file_row.generated_at = metadata.get("generated_at")
            file_row.signed_at = metadata.get("signed_at")
            if not existing:
                session.add(file_row)
            session.commit()

        logger.info(
            "SubmissionFile zapisany public_submission_id=%s internal_submission_id=%s "
            "document_type=%s.",
            wanted,
            submission.id,
            metadata.get("document_type"),
        )
        return True

    def get_file_metadata(self, submission_id: str, filename: str, signed: bool | None = None) -> dict | None:
        from sqlalchemy import select
        from models import FormSubmission, SubmissionFile

        wanted_submission_id = str(submission_id or "").strip()
        wanted_filename = Path(filename).name
        if not wanted_submission_id or not wanted_filename:
            return None

        with self.session_factory() as session:
            try:
                query = (
                    select(SubmissionFile)
                    .join(FormSubmission, FormSubmission.id == SubmissionFile.submission_id)
                    .where(SubmissionFile.public_submission_id == wanted_submission_id)
                    .where(FormSubmission.deleted_at.is_(None))
                    .where(SubmissionFile.filename == wanted_filename)
                )
                if signed is not None:
                    query = query.where(SubmissionFile.signed == bool(signed))
                file_row = session.execute(
                    query.order_by(SubmissionFile.created_at.desc(), SubmissionFile.id.desc())
                ).scalars().first()
                return self._row_to_dict(file_row) if file_row else None
            except SQLAlchemyError as exc:
                self._rollback_and_log_schema_mismatch(session, "documents", wanted_submission_id, exc)
                return None

    def list_submission_files(self, submission_id: str) -> list[dict]:
        from sqlalchemy import select
        from models import FormSubmission, SubmissionFile

        wanted_submission_id = str(submission_id or "").strip()
        if not wanted_submission_id:
            return []
        with self.session_factory() as session:
            try:
                rows = session.execute(
                    select(SubmissionFile)
                    .join(FormSubmission, FormSubmission.id == SubmissionFile.submission_id)
                    .where(SubmissionFile.public_submission_id == wanted_submission_id)
                    .where(FormSubmission.deleted_at.is_(None))
                    .order_by(SubmissionFile.created_at.asc(), SubmissionFile.id.asc())
                ).scalars().all()
                return [self._row_to_dict(row) for row in rows]
            except SQLAlchemyError as exc:
                self._rollback_and_log_schema_mismatch(session, "documents", wanted_submission_id, exc)
                return []

    def get_submission_file_for_document(
        self,
        submission_id: str,
        *,
        document_type: str,
        filename: str = "",
        training_key: str = "",
    ) -> dict | None:
        from sqlalchemy import select
        from models import FormSubmission, SubmissionFile

        wanted_submission_id = str(submission_id or "").strip()
        wanted_document_type = str(document_type or "").strip()
        if not wanted_submission_id or not wanted_document_type:
            return None
        with self.session_factory() as session:
            try:
                query = (
                    select(SubmissionFile)
                    .join(FormSubmission, FormSubmission.id == SubmissionFile.submission_id)
                    .where(SubmissionFile.public_submission_id == wanted_submission_id)
                    .where(FormSubmission.deleted_at.is_(None))
                    .where(SubmissionFile.document_type == wanted_document_type)
                )
                if filename:
                    query = query.where(SubmissionFile.filename == Path(filename).name)
                if training_key:
                    query = query.where(SubmissionFile.training_key == str(training_key))
                row = session.execute(query.order_by(SubmissionFile.created_at.desc())).scalars().first()
                return self._row_to_dict(row) if row else None
            except SQLAlchemyError as exc:
                self._rollback_and_log_schema_mismatch(session, "documents", wanted_submission_id, exc)
                return None

    def get_document_by_type(self, submission_id: str, document_type: str) -> dict | None:
        from sqlalchemy import select
        from models import FormSubmission, SubmissionFile

        wanted_submission_id = str(submission_id or "").strip()
        wanted_document_type = str(document_type or "").strip()
        if not wanted_submission_id or not wanted_document_type:
            return None

        with self.session_factory() as session:
            try:
                file_row = session.execute(
                    select(SubmissionFile)
                    .join(FormSubmission, FormSubmission.id == SubmissionFile.submission_id)
                    .where(SubmissionFile.public_submission_id == wanted_submission_id)
                    .where(FormSubmission.deleted_at.is_(None))
                    .where(SubmissionFile.document_type == wanted_document_type)
                    .order_by(SubmissionFile.created_at.desc())
                ).scalars().first()
                return self._row_to_dict(file_row) if file_row else None
            except SQLAlchemyError as exc:
                self._rollback_and_log_schema_mismatch(session, "documents", wanted_submission_id, exc)
                return None

    def list_workflow_events(self, submission_id: str) -> list[dict]:
        from sqlalchemy import select
        from models import SubmissionWorkflowEvent

        wanted_submission_id = str(submission_id or "").strip()
        if not wanted_submission_id or self.get_by_id(wanted_submission_id) is None:
            return []
        with self.session_factory() as session:
            rows = session.execute(
                select(SubmissionWorkflowEvent)
                .where(SubmissionWorkflowEvent.public_submission_id == wanted_submission_id)
                .order_by(SubmissionWorkflowEvent.created_at.asc(), SubmissionWorkflowEvent.id.asc())
            ).scalars().all()
            return [self._row_to_dict(row) for row in rows]

    def get_latest_submission_decision(self, submission_id: str) -> dict | None:
        decisions = self.list_submission_decisions(submission_id)
        return decisions[-1] if decisions else None

    def list_submission_decisions(self, submission_id: str) -> list[dict]:
        from sqlalchemy import select
        from models import SubmissionDecision

        wanted_submission_id = str(submission_id or "").strip()
        if not wanted_submission_id or self.get_by_id(wanted_submission_id) is None:
            return []
        with self.session_factory() as session:
            rows = session.execute(
                select(SubmissionDecision)
                .where(SubmissionDecision.public_submission_id == wanted_submission_id)
                .order_by(SubmissionDecision.decided_at.asc(), SubmissionDecision.id.asc())
            ).scalars().all()
            return [self._row_to_dict(row) for row in rows]

    def record_workflow_event(self, submission_id: str, event: dict) -> bool:
        from sqlalchemy import select
        from models import FormSubmission, SubmissionWorkflowEvent

        wanted = str(submission_id or "").strip()
        if not wanted:
            return False

        with self.session_factory() as session:
            submission = session.execute(
                select(FormSubmission).where(FormSubmission.submission_id == wanted)
            ).scalar_one_or_none()
            if not submission:
                return False
            session.add(
                SubmissionWorkflowEvent(
                    submission_id=submission.id,
                    public_submission_id=submission.submission_id,
                    form_slug=submission.form_slug,
                    previous_status=str(event.get("previous_status") or ""),
                    new_status=str(event.get("new_status") or ""),
                    previous_step=str(event.get("previous_step") or ""),
                    new_step=str(event.get("new_step") or ""),
                    actor_id=event.get("actor_id"),
                    actor_email=str(event.get("actor_email") or ""),
                    actor_role=str(event.get("actor_role") or "system"),
                    reason=str(event.get("reason") or ""),
                    decision_code=str(event.get("decision_code") or ""),
                    user_message=str(event.get("user_message") or ""),
                    side_effects=dict(event.get("side_effects") or {}),
                    source=str(event.get("source") or "system"),
                )
            )
            session.commit()
        logger.info("Zapisano event workflow dla zgloszenia %s w PostgreSQL.", wanted)
        return True

    def record_workflow_event_once(
        self,
        submission_id: str,
        event: dict,
        *,
        idempotency_key: str,
    ) -> bool:
        from sqlalchemy import select
        from models import FormSubmission, SubmissionWorkflowEvent

        wanted = str(submission_id or "").strip()
        key = str(idempotency_key or "").strip()
        if not wanted or not key:
            return False
        with self.session_factory() as session:
            submission = session.execute(
                select(FormSubmission)
                .where(FormSubmission.submission_id == wanted)
                .with_for_update()
            ).scalar_one_or_none()
            if submission is None:
                return False
            candidates = session.execute(
                select(SubmissionWorkflowEvent).where(
                    SubmissionWorkflowEvent.submission_id == submission.id,
                    SubmissionWorkflowEvent.source == str(event.get("source") or "system"),
                )
            ).scalars().all()
            if any(
                str((candidate.side_effects or {}).get("idempotency_key") or "") == key
                for candidate in candidates
            ):
                session.commit()
                return True
            side_effects = {
                **dict(event.get("side_effects") or {}),
                "idempotency_key": key,
            }
            session.add(SubmissionWorkflowEvent(
                submission_id=submission.id,
                public_submission_id=submission.submission_id,
                form_slug=submission.form_slug,
                previous_status=str(event.get("previous_status") or ""),
                new_status=str(event.get("new_status") or ""),
                previous_step=str(event.get("previous_step") or ""),
                new_step=str(event.get("new_step") or ""),
                actor_id=event.get("actor_id"),
                actor_email=str(event.get("actor_email") or ""),
                actor_role=str(event.get("actor_role") or "system"),
                reason=str(event.get("reason") or ""),
                decision_code=str(event.get("decision_code") or ""),
                user_message=str(event.get("user_message") or ""),
                side_effects=side_effects,
                source=str(event.get("source") or "system"),
            ))
            session.commit()
        return True

    def record_decision(self, submission_id: str, decision: dict) -> bool:
        from sqlalchemy import select
        from models import FormSubmission, SubmissionDecision

        wanted = str(submission_id or "").strip()
        if not wanted:
            return False

        with self.session_factory() as session:
            submission = session.execute(
                select(FormSubmission).where(FormSubmission.submission_id == wanted)
            ).scalar_one_or_none()
            if not submission:
                return False
            session.add(
                SubmissionDecision(
                    submission_id=submission.id,
                    public_submission_id=submission.submission_id,
                    form_slug=submission.form_slug,
                    decision=str(decision.get("decision") or ""),
                    justification=str(decision.get("justification") or ""),
                    officer_id=decision.get("officer_id"),
                    officer_email=str(decision.get("officer_email") or ""),
                    previous_status=str(decision.get("previous_status") or ""),
                    target_status=str(decision.get("target_status") or ""),
                    email_requested=bool(decision.get("email_requested", False)),
                    email_sent=bool(decision.get("email_sent", False)),
                    email_log_id=decision.get("email_log_id"),
                    decided_at=decision.get("decided_at") or datetime.now(timezone.utc),
                )
            )
            session.commit()
        logger.info("Zapisano audyt decyzji dla zgloszenia %s w PostgreSQL.", wanted)
        return True

    def _model_values(self, mapped: dict, *, include_defaults: bool = True) -> dict:
        ignored = {"id"}
        if not include_defaults:
            ignored.update(key for key in mapped if key not in FORM_SUBMISSION_COLUMNS)
        return {
            key: value
            for key, value in mapped.items()
            if key in FORM_SUBMISSION_COLUMNS and key not in ignored
        }

    def _to_dict(self, model) -> dict:
        data = {
            column.name: serialize_value_for_app(column.name, getattr(model, column.name))
            for column in model.__table__.columns
        }
        raw_data_json = getattr(model, "data_json", None)
        if isinstance(raw_data_json, dict):
            for key, value in raw_data_json.items():
                data.setdefault(key, value)
            data["data_json"] = raw_data_json
        data["id"] = model.id
        data["imie"] = data.get("imiona", "")
        data["first_name"] = data.get("imiona", "")
        data["last_name"] = data.get("nazwisko", "")
        data["zamieszkanie_lubuskie"] = data.get("zamieszkuje_lubuskie", "")
        data["praca_lubuskie"] = data.get("pracuje_lubuskie", "")
        data["osoba_z_niepelnosprawnosciami"] = data.get("osoba_niepelnosprawna", "")
        data["accept_regulamin"] = data.get("osw_regulamin", "")
        data["accept_rodo"] = data.get("osw_rodo", "")
        data["accept_odpowiedzialnosc"] = data.get("osw_prawdziwosc", "")
        return data

    def _row_to_dict(self, model) -> dict:
        return {
            column.name: getattr(model, column.name)
            for column in model.__table__.columns
        }

    def _rollback_and_log_schema_mismatch(self, session, area: str, submission_id: str, exc: Exception) -> None:
        try:
            session.rollback()
        except Exception:
            pass
        logger.warning(
            "schema_mismatch area=%s submission_id=%s reason=p4_schema_unavailable error=%s",
            area,
            submission_id,
            exc.__class__.__name__,
            exc_info=True,
        )
