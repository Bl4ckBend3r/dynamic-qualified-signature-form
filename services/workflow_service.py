from __future__ import annotations
from collections.abc import Mapping
from sqlalchemy import select
import logging
from datetime import datetime, timezone
from models import FormSubmission, FormVersion, SubmissionWorkflowEvent
from sqlalchemy.orm import object_session
from statuses import (
    COMPLETED,
    CORRECTED,
    REVIEW_ACCEPTED,
    REVIEW_REJECTED,
    WAITING_FOR_CORRECTION,
    WAITING_FOR_SIGNATURE,
    normalize_status,
)
from services.status_catalog import can_transition, get_status_label
from services.audit_log_service import pending_audit_state
from services.workflow_state_service import FinalOutcome, final_outcome_for_status
from form_loader import evaluate_scoped_condition


logger = logging.getLogger(__name__)


class WorkflowTransitionError(ValueError):
    pass


def current_workflow_step(submission, form_config: dict | None = None) -> str:
    """Resolve an operational step while retaining the stored historical step."""
    if isinstance(submission, Mapping):
        step = submission.get("workflow_step") or submission.get("workflow_stage")
        data = submission.get("data_json") or {}
    else:
        step = getattr(submission, "workflow_step", None) or getattr(submission, "workflow_stage", None)
        data = getattr(submission, "data_json", None) or {}
    workflow = (form_config or {}).get("workflow") or {}
    value = str(step or workflow.get("initial_step") or "submission").strip()
    step_order = [str(item.get("id") or "") for item in workflow.get("steps") or [] if isinstance(item, Mapping)]
    steps = set(step_order)
    upgraded = isinstance(data, Mapping) and bool(data.get("_form_version_upgrade"))
    if upgraded and steps and value not in steps:
        mapping = workflow.get("step_migration") or {}
        mapped = str(mapping.get(value) or "").strip() if isinstance(mapping, Mapping) else ""
        if mapped in steps:
            return mapped
        # An unmapped historical step needs an explicit reconciliation.  Moving
        # it to the first step could repeat decisions or skip signed documents.
        return value
    return value


def workflow_step_document_id(step: Mapping) -> str:
    """Resolve a document step's document, including legacy same-ID steps."""
    from services.workflow_config_service import (
        DOCUMENTS_STAGE_TYPE,
        workflow_stage_type,
    )

    if step.get("document_lifecycle") in {"composite", "group"}:
        return str(step.get("document_id") or "")
    if step.get("document_id"):
        return str(step["document_id"])
    if workflow_stage_type(step) != DOCUMENTS_STAGE_TYPE:
        return ""
    if (step.get("explicit_stage")
            and str(step.get("action") or "none") == "none"
            and step.get("document_lifecycle") in {"composite", "group"}):
        return ""
    step_id = str(step.get("id") or "")
    return step_id.removesuffix("_signature") if step_id.endswith("_signature") else step_id


def workflow_document_action(step: Mapping, document_id: str) -> str:
    """Return the action available for a document on this configured step."""
    if not step or step.get("final") or step.get("document_lifecycle") in {"composite", "group"}:
        return ""
    from services.workflow_config_service import (
        DOCUMENTS_STAGE_TYPE,
        workflow_stage_type,
    )

    if step.get("explicit_stage") and workflow_stage_type(step) == DOCUMENTS_STAGE_TYPE and step.get("action", "none") == "none":
        return ""
    if workflow_step_document_id(step) != document_id:
        return ""
    action = str(step.get("action") or "none")
    if action in {"generate_document", "await_signature"}:
        return action
    if action == "none" and workflow_stage_type(step) == DOCUMENTS_STAGE_TYPE and step.get("id") == f"{document_id}_signature":
        return "await_signature"
    if action == "none" and workflow_stage_type(step) == DOCUMENTS_STAGE_TYPE and step.get("id") == document_id:
        return "generate_document"
    return ""

def workflow_status_label(status_id: str, form_config: dict | None = None) -> str:
    status_id = str(status_id or "").strip()
    if not status_id:
        return "Nieznany status: brak"
    workflow = (form_config or {}).get("workflow") or {}
    labels = {}
    raw_statuses = workflow.get("statuses") or []
    if isinstance(raw_statuses, dict):
        raw_statuses = [{"id": key, **(value if isinstance(value, dict) else {"label": value})} for key, value in raw_statuses.items()]
    if isinstance(raw_statuses, list):
        for status in raw_statuses:
            if isinstance(status, dict) and status.get("id"):
                labels[str(status["id"])] = str(status.get("label") or status.get("name") or status["id"])
    for step in workflow.get("steps") or []:
        if isinstance(step, dict) and step.get("id"):
            label = str(step.get("admin_label") or step.get("user_label") or step.get("label") or step.get("name") or step["id"])
            labels.setdefault(str(step["id"]), label)
            status_code = str(step.get("status") or step.get("status_code") or "").strip()
            if status_code:
                labels.setdefault(status_code, label)
    if status_id in labels:
        return labels[status_id]
    return get_status_label(status_id)


class WorkflowService:
    def __init__(self, submission_repository=None, audit_log_service=None, *, side_effect_handlers=None, workflow_sla_service=None, document_service=None) -> None:
        self.submission_repository = submission_repository
        self.audit_log_service = audit_log_service
        self.side_effect_handlers = dict(side_effect_handlers or {})
        self.workflow_sla_service = workflow_sla_service
        self.document_service = document_service
        self._driving = set()

    def manual_change_stage(self, db, submission: FormSubmission, definition: dict, *,
                            target_step: str, reason: str, actor):
        """Persist an administrator override without executing workflow actions."""
        if not getattr(actor, "id", None):
            raise WorkflowTransitionError("Zmiana etapu wymaga zalogowanego administratora.")
        reason = str(reason or "").strip()
        if not reason:
            raise WorkflowTransitionError("Powód zmiany etapu jest wymagany.")
        if len(reason) > 5000:
            raise WorkflowTransitionError("Powód zmiany etapu jest zbyt długi.")
        if self.audit_log_service is None:
            raise WorkflowTransitionError("Zmiana etapu wymaga obowiązkowego audytu.")
        self.audit_log_service.require_no_pending(submission)
        if submission.form_version_id:
            version = db.get(FormVersion, submission.form_version_id)
            if version is None or version.form.slug != submission.form_slug:
                raise WorkflowTransitionError("Nieprawidłowa wersja workflow zgłoszenia.")
            definition = version.definition_json or {}
        steps = {str(step.get("id") or ""): step for step in
                 ((definition.get("workflow") or {}).get("steps") or [])
                 if isinstance(step, Mapping) and step.get("id") and step.get("active", True) is not False}
        target_step = str(target_step or "").strip()
        target = steps.get(target_step)
        if target is None:
            raise WorkflowTransitionError("Wybierz aktywny etap z workflow tej wersji formularza.")
        old_step = str(submission.workflow_step or submission.workflow_stage or "")
        if target_step == old_step:
            raise WorkflowTransitionError("Wybierz etap inny niż aktualny.")
        target_status = str(target.get("status") or target.get("status_code") or "").strip()
        if not target_status:
            raise WorkflowTransitionError("Wybrany etap nie ma skonfigurowanego statusu.")
        old_status = str(submission.process_status or "")
        now = datetime.now(timezone.utc)
        submission.workflow_step = target_step
        submission.workflow_stage = target_step
        submission.process_status = target_status
        if not submission.legacy_process_status:
            submission.legacy_process_status = old_status
        outcome = final_outcome_for_status(target_status)
        if (target.get("final") or target.get("stage_type") == "final") and outcome == FinalOutcome.ACTIVE:
            outcome = FinalOutcome.COMPLETED
        submission.final_outcome = outcome.value
        submission.updated_at = now
        from models import SubmissionStepDeadline
        for deadline in db.execute(select(SubmissionStepDeadline).where(
            SubmissionStepDeadline.submission_id == submission.id,
            SubmissionStepDeadline.status == "active",
        )).scalars():
            deadline.status = "completed"
            deadline.completed_at = now
        data = dict(submission.data_json or {})
        data.pop("_form_version_reconciliation", None)
        upgrade = dict(data.get("_form_version_upgrade") or {})
        upgrade.pop("workflow_reconciliation", None)
        if upgrade:
            data["_form_version_upgrade"] = upgrade
        submission.data_json = data
        db.add(SubmissionWorkflowEvent(
            submission_id=submission.id, public_submission_id=submission.submission_id,
            form_slug=submission.form_slug, previous_status=old_status,
            new_status=target_status, previous_step=old_step, new_step=target_step,
            actor_id=actor.id, actor_email=str(getattr(actor, "email", "") or ""),
            actor_role=str(getattr(actor, "role", "") or "admin"),
            reason=reason, source="manual_stage_change", created_at=now,
            side_effects={"workflow_actions_executed": False, "documents_changed": False},
        ))
        db.flush()
        return self.audit_log_service.stage_pending(
            submission, event_type="WORKFLOW_STAGE_CHANGED_MANUALLY",
            submission_id=submission.submission_id, form_slug=submission.form_slug,
            old_value={"step": old_step, "status": old_status},
            new_value={"step": target_step, "status": target_status},
            actor=str(getattr(actor, "email", "") or "admin"),
            metadata={"reason": reason, "actor_id": actor.id,
                      "workflow_actions_executed": False},
            required_permission="can_edit_workflow",
            operation_key=f"manual-stage:{submission.id}:{old_step}:{target_step}:{now.isoformat()}",
        )

    @staticmethod
    def _decision_requires_complete_data(submission, decision_code: str) -> bool:
        has_upgrade = bool((submission.data_json or {}).get("_form_version_upgrade"))
        code = str(decision_code or "").strip()
        if not code:
            return has_upgrade
        from services.decision_definition_service import DecisionDefinitionError, DecisionDefinitionService

        try:
            category = str(DecisionDefinitionService().resolve(
                submission, code, scope="submission",
            ).get("semantic_category") or "neutral")
        except DecisionDefinitionError as exc:
            raise WorkflowTransitionError(str(exc)) from exc
        if category in {"negative", "correction"}:
            return False
        return (category == "positive" and bool(submission.form_version_id)) or has_upgrade

    @staticmethod
    def _is_decision_step(step: dict) -> bool:
        from services.workflow_config_service import DOCUMENTS_STAGE_TYPE
        if step.get("stage_type") == "decision" or step.get("type") == "decision":
            return True
        if step.get("stage_type") in {"officer_action", "automatic", "system", "user_action", DOCUMENTS_STAGE_TYPE, "document", "final"} and step.get("explicit_stage"):
            return False
        return bool(step.get("type") == "manual_decision" or step.get("stage_type") == "officer_action"
                    or step.get("requires_officer_action") or step.get("decisions"))

    def enter_submission_review(self, submission: dict, form_config: dict) -> None:
        """Follow the submission edge into a configured manual gate, never past it."""
        if (form_config.get("workflow") or {}).get("flow_mode") == "explicit":
            step = self._find_step(form_config, self.get_current_step(submission, form_config)) or {}
            if step.get("type") == "form_submit" or step.get("stage_type") == "user_action":
                self.advance_after_action(submission, form_config)
            else:
                self.run_automatic_steps(submission, form_config)
            return
        current = self.get_current_step(submission, form_config)
        step = self._find_step(form_config, current) or {}
        if step.get("type") != "form_submit":
            return
        target = self.resolve_next_step(form_config, current, submission_data=submission.get("data_json"))
        review = self._find_step(form_config, target) or {}
        if not self._is_decision_step(review):
            return
        status = review.get("status") or "WAITING_FOR_OFFICER_DECISION"
        if self.transition_to(submission["submission_id"], target, actor="system", metadata={"target_status": status, "reason": "submission_entered_review"}, form_config=form_config):
            submission.update(workflow_step=target, workflow_stage=target, process_status=status)

    def definition_for(self, submission: dict) -> dict:
        """Resolve the immutable snapshot bound to this submission."""
        if not getattr(self.submission_repository, "session_factory", None):
            return {}
        with self.submission_repository.session_factory() as db:
            from models import FormSubmission
            from services.form_version_service import FormVersionService
            row = db.execute(select(FormSubmission).where(
                FormSubmission.submission_id == submission.get("submission_id")
            )).scalar_one_or_none()
            version = FormVersionService().resolve_for_submission(db, row) if row else None
            return dict(version.definition_json or {}) if version else {}

    def advance_after_action(
        self, submission: dict, form_config: dict, *, actor="system",
        replaces_audit_operation_id: str = "",
    ) -> None:
        """Complete the current action, follow its edge and run automatic nodes."""
        if (form_config.get("workflow") or {}).get("flow_mode") != "explicit":
            return
        current = self.get_current_step(submission, form_config)
        step = self._find_step(form_config, current) or {}
        if step.get("stage_type") == "decision" or step.get("final") or step.get("stage_type") == "final":
            return
        from services.documents.document_workflow_service import has_document_workflow, document_step_state
        if has_document_workflow(form_config, step):
            fresh = self.submission_repository.get_by_id(submission["submission_id"]) or {}
            if self.get_current_step(fresh, form_config) != current or not document_step_state(fresh, current).get("completed"):
                raise WorkflowTransitionError("Dokument nie spełnia jeszcze wymaganych warunków zakończenia.")
        target = self.resolve_next_step(form_config, current, submission_data=submission.get("data_json"))
        if target:
            self._enter_configured_step(
                submission, form_config, target, actor=actor,
                replaces_audit_operation_id=replaces_audit_operation_id,
            )
            self.run_automatic_steps(submission, form_config)

    def _enter_configured_step(
        self, submission, form_config, target, *, actor="system",
        replaces_audit_operation_id: str = "",
    ):
        step = self._find_step(form_config, target)
        if not step or step.get("active", True) is False:
            raise WorkflowTransitionError("Przejście wskazuje nieistniejący lub nieaktywny etap.")
        status = step.get("status") or self._status_for_step(target)
        if not self.transition_to(submission["submission_id"], target, actor=actor,
                                  metadata={"target_status": status, "reason": "configured_workflow_edge", "expected_step": self.get_current_step(submission, form_config)},
                                  form_config=form_config,
                                  replaces_audit_operation_id=replaces_audit_operation_id):
            raise WorkflowTransitionError("Nie udało się zapisać przejścia workflow.")
        fresh = self.submission_repository.get_by_id(submission["submission_id"]) or {}
        submission.update(
            workflow_step=fresh.get("workflow_step") or target,
            workflow_stage=fresh.get("workflow_stage") or target,
            process_status=fresh.get("process_status") or status,
        )

    def run_automatic_steps(
        self, submission: dict, form_config: dict, *, replaces_audit_operation_id: str = "",
    ) -> None:
        if (submission.get("data_json") or {}).get("_form_version_reconciliation"):
            raise WorkflowTransitionError("Etap zgłoszenia wymaga uzgodnienia przez administratora.")
        if (form_config.get("workflow") or {}).get("flow_mode") != "explicit":
            return
        from services.submission_decision_service import ConditionalApproval
        if ConditionalApproval.active(submission):
            return

        public_id = submission["submission_id"]

        # Do not execute automatic workflow actions while
        # newly required participant data is incomplete.
        session_factory = getattr(
            self.submission_repository,
            "session_factory",
            None,
        )

        if session_factory:
            from services.form_version_service import FormVersionService

            with session_factory.begin() as db:
                record = db.execute(
                    select(FormSubmission).where(
                        FormSubmission.submission_id == public_id
                    )
                ).scalar_one_or_none()

                if record is not None:
                    marker = (
                        (record.data_json or {})
                        .get("_form_version_upgrade") or {}
                    )

                    if marker:
                        state = (
                            FormVersionService()
                            .refresh_submission_completion(
                                db,
                                record,
                            )
                        )

                        if state["errors"]:
                            # Wait for participant data completion.
                            # This is not a workflow error.
                            return

        if public_id in self._driving:
            return

        self._driving.add(public_id)
        try:
            visited = set()
            handoff_id = replaces_audit_operation_id
            while True:
                current = self.get_current_step(submission, form_config)
                step = self._find_step(form_config, current) or {}
                from services.workflow_config_service import (
                    DOCUMENTS_STAGE_TYPE,
                    workflow_stage_type,
                )
                kind = workflow_stage_type(step)
                action = step.get("action") or "none"
                from services.documents.document_workflow_service import is_document_step
                if is_document_step(step):
                    if current in visited:
                        raise WorkflowTransitionError("Pętla dokumentowa wymaga działania użytkownika lub urzędnika.")
                    visited.add(current)
                    start_args = {"replaces_audit_operation_id": handoff_id} if handoff_id else {}
                    from contextlib import nullcontext
                    from services.documents.document_workflow_service import document_step_state, step_documents
                    from services.observability import trace_declaration_generation

                    has_declaration = any(item.get("id") == "declaration" for item in step_documents(form_config, step))
                    status = (document_step_state(submission, current).get("substate") or "pending") if has_declaration else ""
                    diagnostic_scope = trace_declaration_generation(public_id, current, status) if has_declaration else nullcontext()
                    with diagnostic_scope as diagnostic:
                        if not self.document_service.document_workflow.start(submission, form_config, **start_args):
                            return
                        target = self.resolve_next_step(form_config, current, submission_data=submission.get("data_json"))
                        if diagnostic:
                            diagnostic.stage = "workflow_update"
                        self._enter_configured_step(
                            submission, form_config, target,
                            replaces_audit_operation_id=handoff_id,
                        )
                    handoff_id = ""
                    continue
                if kind in {"decision", "final", "user_action", "officer_action"} or step.get("final"):
                    return
                if kind == DOCUMENTS_STAGE_TYPE and action != "generate_document":
                    return
                if current in visited:
                    raise WorkflowTransitionError("Automatyczna pętla workflow wymaga działania użytkownika lub urzędnika.")
                visited.add(current)
                if action == "generate_document":
                    if not self.document_service or not step.get("document_id"):
                        raise WorkflowTransitionError("Etap generowania nie ma skonfigurowanego dokumentu.")
                    if step["document_id"] == "training_agreement":
                        documents = self.document_service.generate_documents_for_collection(submission, form_config, step["document_id"], "selected_trainings", "training")
                        generated = {"filename": "collection"} if documents and all(d.get("filename") for d in documents) else None
                    else:
                        generated = self.document_service.generate_document(submission, form_config, step["document_id"])
                    if not generated or not generated.get("enabled", True) or not generated.get("filename"):
                        raise WorkflowTransitionError("Nie udało się wykonać akcji dokumentowej etapu.")
                elif action != "none":
                    handler = self.side_effect_handlers.get(action)
                    if not handler:
                        raise WorkflowTransitionError("Brak obsługi skonfigurowanej akcji automatycznej.")
                    handler(submission_id=public_id, submission=submission, target_step=current, metadata={"form_config": form_config})
                target = self.resolve_next_step(form_config, current, submission_data=submission.get("data_json"))
                if not target:
                    return
                self._enter_configured_step(
                    submission, form_config, target,
                    replaces_audit_operation_id=handoff_id,
                )
                handoff_id = ""
        finally:
            self._driving.discard(public_id)

    def validate_automatic_path(self, definition: dict, start_step: str, *, submission_data: dict | None = None) -> None:
        """Validate deterministic post-decision steps before committing the decision."""
        if (definition.get("workflow") or {}).get("flow_mode") != "explicit":
            return
        from services.workflow_config_service import DOCUMENTS_STAGE_TYPE, workflow_stage_type
        from services.documents.document_workflow_service import is_document_step, step_documents

        visited = set()
        current = start_step
        while current:
            step = self._find_step(definition, current)
            if not step or step.get("active") is False:
                raise WorkflowTransitionError("Przejście wskazuje nieistniejący lub nieaktywny etap.")
            kind = workflow_stage_type(step)
            action = step.get("action") or "none"
            if is_document_step(step):
                if not step_documents(definition, step):
                    raise WorkflowTransitionError("Etap dokumentowy nie ma przypisanych dokumentów.")
                return
            if kind in {"decision", "final", "user_action", "officer_action"} or step.get("final"):
                return
            if kind == DOCUMENTS_STAGE_TYPE and action != "generate_document":
                return
            if current in visited:
                raise WorkflowTransitionError("Automatyczna pętla workflow wymaga działania użytkownika lub urzędnika.")
            visited.add(current)
            if action == "generate_document":
                if not self.document_service or not step.get("document_id"):
                    raise WorkflowTransitionError("Etap generowania nie ma skonfigurowanego dokumentu.")
                document = self.document_service.get_document_by_id(definition, step["document_id"])
                if not document or not document.get("enabled", True):
                    raise WorkflowTransitionError("Etap generowania wskazuje brakujący lub nieaktywny dokument.")
            elif action != "none" and action not in self.side_effect_handlers:
                raise WorkflowTransitionError("Brak obsługi skonfigurowanej akcji automatycznej.")
            next_step = self.resolve_next_step(definition, current, submission_data=submission_data)
            if not next_step:
                raise WorkflowTransitionError("Automatyczny etap nie ma skonfigurowanego następnego kroku.")
            current = next_step

    def get_current_step(self, submission: dict, form_config: dict) -> str:
        return current_workflow_step(submission, form_config)

    def transition_to(
        self,
        submission_id: str,
        target_step: str,
        actor: str = "system",
        metadata: dict | None = None,
        form_config: dict | None = None,
        replaces_audit_operation_id: str = "",
    ) -> bool:
        if not self.submission_repository:
            return False
        submission = self.submission_repository.get_by_id(submission_id)
        if not submission:
            return False
        if (submission.get("data_json") or {}).get("_form_version_reconciliation"):
            raise WorkflowTransitionError("Etap zgłoszenia wymaga uzgodnienia przez administratora.")
        prior_marker = pending_audit_state(submission)
        replaces_audit_operation_id = str(replaces_audit_operation_id or "")
        can_replace_marker = bool(
            prior_marker.get("audit_complete")
            and str(prior_marker.get("operation_id") or "") == replaces_audit_operation_id
        )
        if prior_marker and not can_replace_marker:
            raise WorkflowTransitionError(
                "Poprzednia operacja oczekuje na zapis obowiązkowego audytu."
            )
        if can_replace_marker:
            data = dict(submission.get("data_json") or {})
            data.pop("_audit_pending", None)
            submission["data_json"] = data
        if str(submission.get("process_status") or "") in {"AUTO_REJECTED", "RETURNED_FOR_CORRECTION"}:
            raise WorkflowTransitionError("Zgłoszenie wymaga decyzji o poprawie albo ponownego przesłania.")
        if getattr(self.submission_repository, "session_factory", None):
            from services.form_version_service import FormVersionError, FormVersionService
            with self.submission_repository.session_factory() as db:
                model = db.execute(select(FormSubmission).where(FormSubmission.submission_id == submission_id)).scalar_one()
                from services.submission_decision_service import ConditionalApproval
                from services.decision_definition_service import DecisionDefinitionService
                code = str((metadata or {}).get("officer_decision") or "")
                if ConditionalApproval.active(model):
                    negative = bool(code and DecisionDefinitionService().resolve(model, code, scope="submission").get("semantic_category") == "negative")
                    if not negative:
                        try:
                            ConditionalApproval.check(db, model, target_step=target_step)
                        except FormVersionError as exc:
                            raise WorkflowTransitionError(str(exc)) from exc
                if (
                    self._decision_requires_complete_data(model, code)
                    and not ConditionalApproval.active(model)
                ):
                    try:
                        version_service = FormVersionService()

                        if code:
                            category = DecisionDefinitionService().resolve(
                                model, code, scope="submission"
                            ).get("semantic_category")

                            if category == "positive":
                                definition = (
                                    model.form_version.definition_json
                                    if model.form_version
                                    else form_config or {}
                                )

                                if not definition:
                                    raise FormVersionError(
                                        "Brak konfiguracji formularza."
                                    )

                                errors = version_service.submission_data_errors(
                                    model,
                                    definition,
                                    step=current_workflow_step(submission),
                                    db=db,
                                )

                                if errors:
                                    raise FormVersionError(
                                        "Przed pozytywną decyzją uzupełnij wymagane dane."
                                    )

                        version_service.require_submission_data_complete(
                            db, model
                        )

                    except FormVersionError as exc:
                        raise WorkflowTransitionError(str(exc)) from exc
        old_step = current_workflow_step(submission)
        from services.documents.document_workflow_service import has_document_workflow, document_step_state
        if submission.get("form_version_id") and getattr(self.submission_repository, "session_factory", None):
            old_definition = self.definition_for(submission)
            if not old_definition:
                raise WorkflowTransitionError("Brak wersji workflow przypisanej do zgłoszenia.")
        else:
            old_definition = form_config or {}
        old_config = self._find_step(old_definition, old_step) or {}
        self._require_configured_edge(
            old_definition, old_step, target_step,
            decision_code=str((metadata or {}).get("officer_decision") or ""),
            actor=actor, submission_data=submission.get("data_json") or {},
        )
        if target_step != old_step and has_document_workflow(old_definition, old_config) and not document_step_state(submission, old_step).get("completed"):
            raise WorkflowTransitionError("Najpierw zakończ wymagane czynności dokumentu.")
        target_status = str((metadata or {}).get("target_status") or self._status_for_step(target_step))
        raw_side_effects = (metadata or {}).get("side_effects") or []
        requested_side_effects = (
            list(raw_side_effects)
            if isinstance(raw_side_effects, (list, tuple, set))
            else []
        )
        if self.audit_log_service and hasattr(
            self.submission_repository, "apply_workflow_transition_with_audit"
        ):
            marker = self.audit_log_service.stage_pending(
                submission,
                event_type="WORKFLOW_STATUS_CHANGED",
                submission_id=submission_id,
                form_slug=submission.get("form_slug", ""),
                old_value=old_step,
                new_value=target_step,
                actor=actor,
                metadata={
                    "reason": str((metadata or {}).get("reason") or ""),
                    "target_status": target_status,
                },
                required_permission="can_edit_workflow",
                continuation={
                    "kind": "workflow_transition",
                    "previous_step": old_step,
                    "new_step": target_step,
                    "requested_side_effects": requested_side_effects,
                },
                operation_key="|".join(
                    (
                        str(submission.get("updated_at") or submission.get("created_at") or ""),
                        str(submission.get("process_status") or ""),
                        old_step,
                        target_step,
                        str((metadata or {}).get("officer_decision") or ""),
                    )
                ),
            )
            updates = {
                "workflow_step": target_step,
                "workflow_stage": target_step,
                "process_status": target_status,
                "legacy_process_status": str(submission.get("legacy_process_status") or submission.get("process_status") or ""),
                "final_outcome": final_outcome_for_status(target_status).value,
            }
            if isinstance((metadata or {}).get("document_states"), dict):
                updates["document_states"] = dict((metadata or {})["document_states"])
            if (metadata or {}).get("officer_decision"):
                updates["officer_decision"] = str((metadata or {})["officer_decision"])
            event = {
                "previous_status": submission.get("process_status"),
                "new_status": target_status,
                "previous_step": old_step,
                "new_step": target_step,
                "actor_role": actor,
                "reason": str((metadata or {}).get("reason") or ""),
                "decision_code": str((metadata or {}).get("officer_decision") or ""),
                "user_message": str((metadata or {}).get("user_message") or ""),
                "side_effects": {"audit_operation_id": marker["operation_id"]},
                "source": "workflow_transition_to",
            }
            updated = self.submission_repository.apply_workflow_transition_with_audit(
                submission_id,
                updates,
                event,
                marker,
                expected_step=(metadata or {}).get("expected_step") or old_step,
                replaces_audit_operation_id=replaces_audit_operation_id,
            )
            if not updated:
                return False
            logger.info(
                "workflow_transition",
                extra={"event": "workflow_transition", "operation": "workflow_transition", "workflow_step": target_step},
            )
            try:
                self.audit_log_service.write_pending(marker)
                if not self.submission_repository.mark_required_audit_complete(
                    submission_id, str(marker.get("operation_id") or "")
                ):
                    raise RuntimeError("Nie udało się potwierdzić obowiązkowego audytu.")
            except Exception as exc:
                logger.exception(
                    "workflow_required_audit_pending submission_id=%s error_type=%s",
                    submission_id,
                    exc.__class__.__name__,
                )
                raise WorkflowTransitionError(
                    "Przejście zapisano, ale obowiązkowy audyt oczekuje na ponowienie."
                ) from exc
            self.resume_audited_transition(
                self.submission_repository.get_by_id(submission_id),
                old_definition,
                {**marker["continuation"], "_audit_operation_id": marker["operation_id"]},
            )
            return True

        side_effects = self._run_side_effects(
            requested_side_effects,
            submission_id=submission_id,
            submission=submission,
            target_step=target_step,
            metadata=metadata or {},
        )
        updates = {
            "workflow_step": target_step,
            "workflow_stage": target_step,
            "process_status": target_status,
            "legacy_process_status": str(submission.get("legacy_process_status") or submission.get("process_status") or ""),
            "final_outcome": final_outcome_for_status(target_status).value,
        }
        if isinstance((metadata or {}).get("document_states"), dict):
            updates["document_states"] = dict((metadata or {})["document_states"])
        if (metadata or {}).get("officer_decision"):
            updates["officer_decision"] = str((metadata or {})["officer_decision"])
        expected_step = (metadata or {}).get("expected_step")
        if expected_step is not None and hasattr(self.submission_repository, "update_if_workflow_step"):
            updated = self.submission_repository.update_if_workflow_step(submission_id, expected_step, updates)
        else:
            updated = self.submission_repository.update(submission_id, updates)
        if updated:
            logger.info(
                "workflow_transition",
                extra={"event": "workflow_transition", "operation": "workflow_transition", "workflow_step": target_step},
            )
            self._record_workflow_event(
                submission_id,
                previous_status=submission.get("process_status"),
                new_status=updates["process_status"],
                previous_step=old_step,
                new_step=target_step,
                actor=actor,
                reason=str((metadata or {}).get("reason") or ""),
                decision_code=str((metadata or {}).get("officer_decision") or ""),
                user_message=str((metadata or {}).get("user_message") or ""),
                side_effects=side_effects,
                source="workflow_transition_to",
            )
        if updated and self.audit_log_service:
            self.audit_log_service.log_event(
                "WORKFLOW_STATUS_CHANGED",
                submission_id,
                submission.get("form_slug", ""),
                old_value=old_step,
                new_value=target_step,
                actor=actor,
                metadata=metadata or {},
            )
        if updated:
            self._transition_sla(submission_id, old_step, target_step)
            self.dispatch_persisted_workflow_event(submission_id, source="workflow_transition_to")
        return updated

    def transition_submission(
        self,
        submission,
        target_status: str,
        *,
        actor: str = "system",
        reason: str = "",
        target_step: str | None = None,
        strict: bool = False,
        decision_code: str = "",
        audit_operation_key: str = "",
        audit_permission: str = "",
        audit_continuation: dict | None = None,
    ):
        db = object_session(submission) if hasattr(submission, "_sa_instance_state") else None
        if getattr(submission, "deleted_at", None) is not None:
            raise WorkflowTransitionError("Zgłoszenie jest archiwalne.")
        if (getattr(submission, "data_json", None) or {}).get("_form_version_reconciliation"):
            raise WorkflowTransitionError("Etap zgłoszenia wymaga uzgodnienia przez administratora.")
        if pending_audit_state({"data_json": getattr(submission, "data_json", {})}):
            raise WorkflowTransitionError(
                "Poprzednia operacja oczekuje na zapis obowiązkowego audytu."
            )
        old_status = getattr(submission, "process_status", None)
        from services.submission_decision_service import ConditionalApproval
        from services.form_version_service import FormVersionError
        condition_closed = None
        if db is not None and ConditionalApproval.active(submission):
            try:
                from services.decision_definition_service import DecisionDefinitionService
                negative = bool(decision_code and DecisionDefinitionService().resolve(
                    submission, decision_code, scope="submission",
                ).get("semantic_category") == "negative")
                if not negative:
                    condition_closed = ConditionalApproval.check(db, submission, target_step=target_step, settle=True)
                    if ConditionalApproval.active(submission) and final_outcome_for_status(target_status) != FinalOutcome.ACTIVE:
                        raise FormVersionError("Przed zakończeniem sprawy uzupełnij wymagane dane.")
            except FormVersionError as exc:
                raise WorkflowTransitionError(str(exc)) from exc
        if old_status in {"AUTO_REJECTED", "RETURNED_FOR_CORRECTION"}:
            raise WorkflowTransitionError("Zgłoszenie wymaga decyzji o poprawie albo ponownego przesłania.")

        if (
            db is not None
            and str(actor or "").strip().lower()
            in {"participant", "user"}
            and self._decision_requires_complete_data(
                submission,
                decision_code,
            )
        ):

            from services.form_version_service import FormVersionError, FormVersionService
            try:
                FormVersionService().require_submission_data_complete(db, submission)
            except FormVersionError as exc:
                raise WorkflowTransitionError(str(exc)) from exc
        old_step = current_workflow_step(submission)
        from services.documents.document_workflow_service import has_document_workflow, document_step_state
        version = getattr(submission, "form_version", None)
        if getattr(submission, "form_version_id", None) and version is None:
            raise WorkflowTransitionError("Brak wersji workflow przypisanej do zgłoszenia.")
        definition = (version.definition_json if version else {}) or {}
        current_config = self._find_step(definition, old_step) or {}
        if target_step is not None:
            self._require_configured_edge(
                definition, old_step, target_step, decision_code=decision_code,
                item_completion=reason.startswith("item_decision_completion:ALL:"),
                actor=actor, submission_data=getattr(submission, "data_json", None) or {},
            )
        if has_document_workflow(definition, current_config) and (target_step != old_step or target_status != old_status):
            if not document_step_state({"document_states": submission.document_states}, old_step).get("completed"):
                raise WorkflowTransitionError("Najpierw zakończ wymagane czynności dokumentu.")
        transition_allowed = can_transition(old_status, target_status)
        if strict and not transition_allowed:
            raise ValueError(f"Niedozwolone przejście statusu: {old_status} -> {target_status}")
        submission.process_status = target_status
        if target_step is not None:
            submission.workflow_step = target_step
            if hasattr(submission, "workflow_stage"):
                submission.workflow_stage = target_step
        if hasattr(submission, "legacy_process_status") and not submission.legacy_process_status:
            submission.legacy_process_status = str(old_status or "")
        if hasattr(submission, "final_outcome"):
            submission.final_outcome = final_outcome_for_status(target_status).value
        new_step = current_workflow_step(submission)
        if self.workflow_sla_service and old_step != new_step:
            if db is not None:
                self.workflow_sla_service.transition(
                    db,
                    submission,
                    previous_step=old_step,
                    new_step=new_step,
                )
        self._record_workflow_event(
            getattr(submission, "submission_id", ""),
            previous_status=old_status,
            new_status=target_status,
            previous_step=old_step,
            new_step=new_step,
            actor=actor,
            reason=reason,
            decision_code=decision_code,
            user_message="",
            side_effects={},
            source="workflow_transition_submission",
            db=db,
        )
        logger.info(
            "workflow_transition",
            extra={"event": "workflow_transition", "operation": "workflow_transition", "workflow_step": new_step},
        )
        if self.audit_log_service:
            self.audit_log_service.stage_pending(
                submission,
                event_type="WORKFLOW_STATUS_CHANGED",
                submission_id=getattr(submission, "submission_id", ""),
                form_slug=getattr(submission, "form_slug", ""),
                old_value=old_status,
                new_value=target_status,
                actor=actor,
                metadata={"reason": reason, "validated": transition_allowed,
                          "conditional_approval_resolved": condition_closed},
                required_permission=audit_permission,
                continuation=(
                    {**audit_continuation, "new_step": new_step}
                    if audit_continuation and audit_continuation.get("kind") in {
                        "officer_decision", "repeatable_item_decision"
                    }
                    else audit_continuation
                ),
                operation_key=audit_operation_key,
            )
        return submission

    def can_execute_step(self, submission: dict, form_config: dict, step_id: str) -> bool:
        current = self.get_current_step(submission, form_config)
        if current == step_id:
            return True
        if self._is_decision_step(self._find_step(form_config, current) or {}):
            return False
        available = self.get_available_actions(submission, form_config)
        return any(action.get("target_step") == step_id for action in available)

    def _require_configured_edge(
        self, definition: dict, current: str, target: str, *,
        decision_code: str = "", item_completion: bool = False,
        actor: str = "system", submission_data: dict | None = None,
    ) -> None:
        """Reject a shortcut around an explicit workflow gate."""
        workflow = definition.get("workflow") or {}
        if workflow.get("flow_mode") != "explicit" or target == current:
            return
        step = self._find_step(definition, current)
        if not step:
            raise WorkflowTransitionError("Bieżący etap nie występuje w wersji workflow zgłoszenia.")
        if step.get("stage_type") == "decision" or step.get("type") in {"decision", "manual_decision"} or step.get("decisions"):
            if item_completion and step.get("decision_scope") == "item":
                expected = step.get("completion_next")
            elif decision_code:
                expected = self.resolve_next_step(definition, current, decision_code)
            else:
                expected = None
        else:
            if step.get("final") or step.get("stage_type") == "final":
                expected = None
            elif (step.get("stage_type") == "officer_action" or step.get("requires_officer_action")) and actor == "system":
                expected = None
            else:
                expected = self.resolve_next_step(definition, current, submission_data=submission_data)
        if str(expected or "") != str(target or ""):
            raise WorkflowTransitionError("Przejście pomija wymagany etap lub nie wynika z grafu workflow.")

    def get_available_actions(self, submission: dict, form_config: dict) -> list[dict]:
        current_step = self._find_step(form_config, self.get_current_step(submission, form_config))
        if not current_step:
            return []
        from services.documents.document_workflow_service import has_document_workflow
        if has_document_workflow(form_config, current_step):
            return []  # Only lifecycle-specific download/upload actions can complete this stage.
        if self._is_decision_step(current_step):
            configured = [item for item in (form_config.get("workflow") or {}).get("decision_types", [])
                          if item.get("active", True) and item.get("step_id") == current_step.get("id")]
            if configured:
                return [{"id": item["code"], "label": item.get("label") or item["code"], "target_step": item.get("target_step")} for item in configured]
            return [
                {"id": decision, "label": decision, "target_step": target}
                for decision, target in (current_step.get("decisions") or {}).items()
            ]
        if current_step.get("transitions"):
            try:
                next_step = self.resolve_next_step(
                    form_config,
                    str(current_step.get("id") or ""),
                    submission_data=dict(submission.get("data_json") or submission),
                )
            except WorkflowTransitionError:
                return []
        else:
            next_step = current_step.get("next")
        return [{"id": "next", "label": "Next", "target_step": next_step}] if next_step else []

    def resolve_next_step(
        self,
        form_config: dict,
        current_step: str,
        decision: str | None = None,
        submission_data: dict | None = None,
    ) -> str | None:
        step = self._find_step(form_config, current_step)
        if not step:
            return None
        if decision is not None:
            configured = next((item for item in (form_config.get("workflow") or {}).get("decision_types", [])
                               if item.get("active", True) and item.get("step_id") == current_step and item.get("code") == decision), None)
            if configured:
                return configured.get("target_step")
            return (step.get("decisions") or {}).get(decision)
        if self._is_decision_step(step) and not ((form_config.get("workflow") or {}).get("flow_mode") == "explicit" and step.get("stage_type") != "decision"):
            return None
        transitions = [item for item in step.get("transitions") or [] if isinstance(item, dict)]
        if transitions:
            values = dict(submission_data or {})
            matches = [
                item for item in transitions
                if evaluate_scoped_condition(item.get("when"), root_data=values, current_data=values)
            ]
            if len(matches) != 1:
                raise WorkflowTransitionError(
                    f"Etap '{current_step}' wymaga dokładnie jednego pasującego przejścia warunkowego; znaleziono {len(matches)}."
                )
            target = str(matches[0].get("next") or "").strip()
            if not target:
                raise WorkflowTransitionError(f"Przejście warunkowe etapu '{current_step}' nie ma celu.")
            return target
        return step.get("next")

    def complete_officer_action(self, submission, form_config, expected_step, *, actor):
        current = self.get_current_step(submission, form_config)
        step = self._find_step(form_config, current) or {}
        if form_config.get("workflow", {}).get("flow_mode") != "explicit" or current != expected_step or step.get("stage_type") != "officer_action":
            raise WorkflowTransitionError("Akcja urzędnika nie jest dostępna na bieżącym etapie.")
        self.advance_after_action(submission, form_config, actor=actor)

    def request_correction(
        self,
        submission_id: str,
        message: str,
        fields: list[str],
        actor: str = "officer",
    ) -> bool:
        if not self.submission_repository:
            return False
        submission_before = self.submission_repository.get_by_id(submission_id) or {}
        if pending_audit_state(submission_before):
            raise WorkflowTransitionError(
                "Poprzednia operacja oczekuje na zapis obowiązkowego audytu."
            )
        definition = self.definition_for(submission_before)
        if definition.get("workflow", {}).get("flow_mode") == "explicit":
            raise WorkflowTransitionError("Wybierz skonfigurowaną opcję decyzji kierującą do poprawy.")
        updates = {
            "correction_required": "Tak",
            "correction_message": message,
            "correction_fields": ",".join(fields),
            "correction_requested_at": datetime.now(timezone.utc).isoformat(),
            "process_status": WAITING_FOR_CORRECTION,
            "workflow_step": "waiting_for_correction",
            "workflow_stage": "waiting_for_correction",
            "final_outcome": FinalOutcome.ACTIVE.value,
            "legacy_process_status": str(
                submission_before.get("legacy_process_status") or submission_before.get("process_status") or ""
            ),
            "officer_decision": "correction_required",
        }
        updated = self.submission_repository.update(submission_id, updates)
        if updated:
            self._record_workflow_event(
                submission_id,
                previous_status=submission_before.get("process_status"),
                new_status=WAITING_FOR_CORRECTION,
                previous_step=submission_before.get("workflow_step"),
                new_step="waiting_for_correction",
                actor=actor,
                reason=message,
                decision_code="correction_required",
                user_message=message,
                side_effects={},
                source="workflow_request_correction",
            )
        if updated and self.audit_log_service:
            submission = self.submission_repository.get_by_id(submission_id) or {}
            self.audit_log_service.log_event(
                "OFFICER_DECISION_CHANGED",
                submission_id,
                submission.get("form_slug", ""),
                new_value=WAITING_FOR_CORRECTION,
                actor=actor,
                metadata={"message": message, "fields": fields},
            )
        return updated

    def submit_correction(
        self,
        submission_id: str,
        corrected_data: dict,
        actor: str = "participant",
    ) -> bool:
        if not self.submission_repository:
            return False
        updates = {
            **corrected_data,
            "correction_completed_at": datetime.now(timezone.utc).isoformat(),
        }
        return self.submission_repository.update(submission_id, updates)

    def mark_corrected(self, submission_id: str, actor: str = "system") -> bool:
        if not self.submission_repository:
            return False
        submission = self.submission_repository.get_by_id(submission_id) or {}
        definition = self.definition_for(submission)
        if definition.get("workflow", {}).get("flow_mode") == "explicit":
            self.submission_repository.update(submission_id, {"correction_required": "Nie"})
            self.advance_after_action(submission, definition, actor=actor)
            return True
        updated = self.submission_repository.update(
            submission_id,
            {
                "correction_required": "Nie",
                "process_status": CORRECTED,
                "workflow_step": "officer_review",
                "workflow_stage": "officer_review",
                "final_outcome": FinalOutcome.ACTIVE.value,
            },
        )
        if updated:
            self._record_workflow_event(
                submission_id,
                previous_status=submission.get("process_status"),
                new_status=CORRECTED,
                previous_step=submission.get("workflow_step"),
                new_step="officer_review",
                actor=actor,
                reason="correction_submitted",
                decision_code="",
                user_message="",
                side_effects={},
                source="workflow_mark_corrected",
            )
        return updated

    def _find_step(self, form_config: dict, step_id: str) -> dict | None:
        for step in (form_config.get("workflow") or {}).get("steps", []):
            if step.get("id") == step_id:
                return {**step, "explicit_stage": True} if form_config["workflow"].get("flow_mode") == "explicit" else step
        return None

    def status_for_step(self, form_config: dict, step_id: str) -> str:
        step = self._find_step(form_config, step_id)

        if step:
            configured_status = str(step.get("status") or "").strip()
            if configured_status:
                return configured_status

        return self._status_for_step(step_id)

    def _status_for_step(self, step_id: str) -> str:
        if step_id == "completed":
            return COMPLETED
        if step_id == "end_rejected":
            return REVIEW_REJECTED
        if "signature" in step_id:
            return WAITING_FOR_SIGNATURE
        if step_id in {"declaration", "agreement"}:
            return REVIEW_ACCEPTED
        return normalize_status(step_id.upper())

    def _record_workflow_event(
        self,
        submission_id: str,
        *,
        previous_status: str | None,
        new_status: str | None,
        previous_step: str | None,
        new_step: str | None,
        actor: str,
        reason: str,
        decision_code: str = "",
        user_message: str = "",
        side_effects: dict | None = None,
        source: str,
        db=None,
    ) -> bool:
        actor_value = str(actor or "system").strip() or "system"
        recorded_previous = str(previous_status or "")
        recorded_new = str(new_status or "")
        if db is not None:
            submission = db.execute(
                select(FormSubmission).where(FormSubmission.submission_id == submission_id)
            ).scalar_one_or_none()
            if submission is None:
                return False
            db.add(SubmissionWorkflowEvent(
                submission_id=submission.id,
                public_submission_id=submission.submission_id,
                form_slug=submission.form_slug,
                previous_status=recorded_previous,
                new_status=recorded_new,
                previous_step=previous_step or "",
                new_step=new_step or "",
                actor_role=actor_value,
                reason=reason,
                decision_code=decision_code,
                user_message=user_message,
                side_effects=dict(side_effects or {}),
                source=source,
            ))
            return True
        if not self.submission_repository or not hasattr(self.submission_repository, "record_workflow_event"):
            return False
        try:
            return bool(
                self.submission_repository.record_workflow_event(
                    submission_id,
                    {
                        "previous_status": recorded_previous,
                        "new_status": recorded_new,
                        "previous_step": previous_step or "",
                        "new_step": new_step or "",
                        "actor_role": actor_value,
                        "reason": reason,
                        "decision_code": decision_code,
                        "user_message": user_message,
                        "side_effects": dict(side_effects or {}),
                        "source": source,
                    },
                )
            )
        except Exception:
            return False

    def dispatch_persisted_workflow_event(
        self, submission_id: str, *, source: str = "", audit_operation_id: str = ""
    ) -> None:
        """Consume a committed workflow event after required audit has completed."""
        from flask import current_app, has_app_context
        from models import Form

        if not has_app_context() or not getattr(self.submission_repository, "session_factory", None):
            return
        try:
            with self.submission_repository.session_factory() as db:
                submission = db.execute(select(FormSubmission).where(
                    FormSubmission.submission_id == submission_id
                )).scalar_one_or_none()
                if submission is None or pending_audit_state(submission) and not pending_audit_state(submission).get("audit_complete"):
                    return
                events = db.execute(select(SubmissionWorkflowEvent).where(
                    SubmissionWorkflowEvent.submission_id == submission.id,
                    *((SubmissionWorkflowEvent.source == source,) if source else ()),
                ).order_by(SubmissionWorkflowEvent.id.desc()).limit(
                    20 if not audit_operation_id else None
                )).scalars().all()
                event = next((item for item in events if not audit_operation_id or
                              (item.side_effects or {}).get("audit_operation_id") == audit_operation_id), None)
                if event is None:
                    return
                form = db.execute(select(Form).where(Form.slug == submission.form_slug)).scalar_one_or_none()
                if form is None:
                    return
                current_app.extensions["services"].mail_dispatch_service.dispatch_workflow_trigger_event(
                    db=db, form=form, submission=submission, event=event
                )
                db.commit()
        except Exception:
            logger.exception("workflow_mail_dispatch_failed submission_id=%s source=%s", submission_id, source)

    def _transition_sla(self, submission_id: str, previous_step: str, new_step: str) -> None:
        if not self.workflow_sla_service or not hasattr(self.submission_repository, "session_factory"):
            return
        with self.submission_repository.session_factory() as db:
            model = db.execute(
                select(FormSubmission).where(FormSubmission.submission_id == submission_id)
            ).scalar_one_or_none()
            if model is None:
                return
            self.workflow_sla_service.transition(
                db,
                model,
                previous_step=previous_step,
                new_step=new_step,
            )
            db.commit()

    def resume_audited_transition(self, submission: dict, form_config: dict, continuation: dict) -> None:
        marker = pending_audit_state(submission)
        operation_id = str(continuation.get("_audit_operation_id") or "")
        if marker and not (
            marker.get("audit_complete") and str(marker.get("operation_id") or "") == operation_id
        ):
            raise WorkflowTransitionError(
                "Poprzednia operacja oczekuje na zapis obowiązkowego audytu."
            )
        submission_id = str(submission.get("submission_id") or "")
        previous_step = str(continuation.get("previous_step") or "")
        new_step = str(continuation.get("new_step") or "")
        results = self._run_side_effects(
            continuation.get("requested_side_effects") or [],
            submission_id=submission_id,
            submission=submission,
            target_step=new_step,
            metadata={"reason": "required_audit_retry"},
        )
        if any(item.get("status") == "failed" for item in results.values()):
            raise WorkflowTransitionError("Efekt uboczny workflow wymaga ponowienia.")
        self.dispatch_persisted_workflow_event(
            submission_id, source="workflow_transition_to", audit_operation_id=operation_id
        )
        self._transition_sla(submission_id, previous_step, new_step)
        refreshed = self.submission_repository.get_by_id(submission_id) if self.submission_repository else None
        if refreshed:
            self.run_automatic_steps(
                refreshed, form_config, replaces_audit_operation_id=operation_id,
            )
        if marker:
            current = pending_audit_state(self.submission_repository.get_by_id(submission_id) or {})
            if str(current.get("operation_id") or "") == operation_id:
                self.submission_repository.clear_required_audit(submission_id, operation_id)

    def _run_side_effects(
        self,
        requested,
        *,
        submission_id: str,
        submission: dict,
        target_step: str,
        metadata: dict,
    ) -> dict:
        """Execute configured transition actions through one controlled registry."""

        results: dict[str, dict] = {}
        for raw_name in requested if isinstance(requested, (list, tuple, set)) else []:
            name = str(raw_name or "").strip()
            if not name:
                continue
            handler = self.side_effect_handlers.get(name)
            if handler is None:
                results[name] = {"status": "skipped", "reason": "handler_not_configured"}
                continue
            try:
                value = handler(
                    submission_id=submission_id,
                    submission=submission,
                    target_step=target_step,
                    metadata=metadata,
                )
                results[name] = {"status": "completed", "result": value}
            except Exception as exc:
                results[name] = {"status": "failed", "error": str(exc)}
        return results
