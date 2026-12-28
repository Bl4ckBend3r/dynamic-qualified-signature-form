"""Composite document actions owned by DocumentService, using its files and renderer."""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
from uuid import uuid4
import json
import logging
import time
from services.signature_review_service import (
    ALREADY_PENDING_MESSAGE,
    PENDING_MESSAGE,
    PENDING_SIGNATURE_STATUS,
    REJECTED_MESSAGE,
    REVIEW_OUTCOME,
    finish_verification,
    has_pending_review,
    pending_review,
    review_of,
)


VERIFICATION_MESSAGES = {
    "SIGNATURE_PRESENT": "Wykryto podpis elektroniczny.",
    "NO_SIGNATURE": "Nie wykryto podpisu elektronicznego. Podpisz dokument i wgraj go ponownie.",
    "VERIFICATION_ERROR": "Nie udało się ustalić obecności podpisu. Sprawdź, czy plik PDF nie jest uszkodzony, i wgraj go ponownie.",
    REVIEW_OUTCOME: PENDING_MESSAGE,
    "SIGNATURE_REVIEW_REJECTED": REJECTED_MESSAGE,
}

from flask import current_app

from services.signatures.detector import detection_message

from services.upload_validation import validate_pdf_upload
from services.workflow_state_service import DocumentState
from services.training_service import parse_training_snapshots
from services.document_naming_service import build_uploaded_document_filename


logger = logging.getLogger(__name__)


DOCUMENT_SUBSTATES = {
    "collect_data": "Uzupełnienie danych dokumentu",
    "generating": "Generowanie dokumentu",
    "ready": "Dokument gotowy do pobrania",
    "awaiting_signature": "Podpisanie dokumentu",
    "upload": "Wgranie podpisanego dokumentu",
    "verifying": "Sprawdzanie obecności podpisu",
    "verification_failed": "Nie wykryto podpisu",
    "signature_review": "Sprawdzanie dokumentu przez urząd",
    "verification_error": "Nie udało się odczytać PDF",
    "participant_signed": "Dokument podpisany przez uczestnika",
    "awaiting_office_signature": "Oczekiwanie na podpis urzędu",
    "office_signed": "Dokument podpisany przez urząd",
    "signed": "Dokument podpisany",
    "completed": "Etap dokumentowy zakończony",
    "failed": "Błąd przygotowania dokumentu",
}
STATE_CODES = {
    "generating": DocumentState.PENDING.value,
    "ready": DocumentState.READY.value,
    "awaiting_signature": DocumentState.WAITING_FOR_SIGNATURE.value,
    "upload": DocumentState.WAITING_FOR_SIGNATURE.value,
    "verification_failed": DocumentState.SIGNATURE_INVALID.value,
    "signed": DocumentState.SIGNED.value,
    "completed": DocumentState.SIGNED.value,
}

def _signature_document_message(
    *,
    signature_valid: bool,
    signature_outcome: str,
    document_status: str,
    verification=None,
) -> str:
    if signature_valid:
        signature_message = detection_message(
            "SIGNATURE_PRESENT", int((verification or {}).get("signature_count") or 1))
    else:
        detail = VERIFICATION_MESSAGES.get(
            signature_outcome,
            detection_message("VERIFICATION_ERROR"),
        )
        signature_message = detail

    return signature_message


def is_document_step(step):
    """Return whether ``step`` uses the document-group runtime.

    A historical action node may still have ``type=document``.  Its explicit
    generate/await action must remain in the legacy action runtime.
    """
    from services.workflow_config_service import (
        DOCUMENTS_STAGE_TYPE,
        workflow_stage_type,
    )

    if workflow_stage_type(step) != DOCUMENTS_STAGE_TYPE:
        return False
    if str(step.get("action") or "none") != "none":
        return False
    if step.get("document_lifecycle") in {"composite", "group"}:
        return True
    raw_stage_type = str(step.get("stage_type") or "").strip()
    return raw_stage_type == DOCUMENTS_STAGE_TYPE and not step.get("explicit_stage")


def document_policy(step, document):
    policy = dict(document.get("lifecycle") or {})
    policy.update(step.get("document_options") or {})
    participant = policy.get("participant_signature", document.get("signature_required", True))
    return {
        "generate": policy.get("generate", document.get("kind", "generated_pdf") == "generated_pdf"),
        "download": policy.get("download", True),
        "participant_signature": participant,
        "office_signature": policy.get("office_signature", False),
        "signature_verification": policy.get("signature_verification", True),
        "upload_required": policy.get("upload_required", participant or document.get("kind") != "generated_pdf"),
    }


def participant_document_label(document):
    return str(document.get("participant_label") or document.get("label") or "").strip() or "Dokument"


def step_documents(definition, step):
    """Return all active documents assigned to this workflow step."""
    from services.form_config_service import FormConfigService
    from services.workflow_config_service import is_participant_stage

    step_id = str(step.get("id") or "").strip()
    if not step_id or not is_participant_stage(
        step,
        definition.get("workflow") or {},
    ):
        return []

    documents = FormConfigService().normalize_documents_config(definition)

    assigned = [
        document
        for document in documents
        if document.get("enabled", True)
        and str(document.get("workflow_step") or "").strip() == step_id
    ]

    # Legacy FormVersion: jeden dokument wskazany bezpośrednio przez step.
    legacy_document_id = str(step.get("document_id") or "").strip()
    if legacy_document_id and not any(
        str(document.get("id") or "") == legacy_document_id
        for document in assigned
    ):
        legacy = next((
            document for document in documents
            if document.get("enabled", True)
            and str(document.get("id") or "") == legacy_document_id
            and not str(document.get("workflow_step") or "").strip()
        ), None)
        if legacy:
            assigned.append(legacy)

    assigned = sorted(
        assigned,
        key=lambda document: (
            int(document.get("order") or 0),
            str(document.get("id") or ""),
        ),
    )
    from services.documents.declaration_flow_service import DeclarationFlowService
    for document in assigned:
        if str(document.get("id") or "") == "declaration":
            document["fields"] = DeclarationFlowService.submission_document_fields(
                document,
                definition,
            )
    return assigned


def group_document_policy(step, document):
    legacy_document_id = str(step.get("document_id") or "").strip()

    legacy_step_policy = (
        step
        if legacy_document_id
        and str(document.get("id") or "") == legacy_document_id
        else {}
    )

    return document_policy(legacy_step_policy, document)

def uses_document_group(definition, step):
    return is_document_step(step) and bool(step_documents(definition, step))


def has_document_workflow(definition, step):
    return uses_document_group(definition, step)


def document_states(row):
    states = row.get("document_states") or {}
    if isinstance(states, str):
        states = json.loads(states)
    return states if isinstance(states, dict) else {}


def document_step_state(row, step_id):
    return deepcopy((document_states(row).get("workflow_documents") or {}).get(step_id) or {})


def _legacy_primary_item(state):
    """Translate a pre-group step state (``files``/``signatures``) to document fields.

    Files used to be described only by ``files[].filename`` and
    ``signatures[instance][role]``; without the translation a case started before the
    change loses its download, signing and upload actions.
    """
    item = {key: deepcopy(value) for key, value in state.items() if key not in {"documents", "completed"}}
    signatures = state.get("signatures") or {}
    for source in state.get("files") or []:
        key = str(source.get("training_key") or "")
        roles = signatures.get(key or "document") or {}
        target = item.setdefault("instances", {}).setdefault(key, {}) if key else item
        for name, filename in (("generated_filename", source.get("filename")),
                               ("uploaded_filename", roles.get("participant")),
                               ("office_filename", roles.get("office"))):
            if filename:
                target.setdefault(name, filename)
        if key and state.get("completed"):
            target.setdefault("completed", True)
    return item


def document_item_state(
    row,
    step_id,
    document_id,
    *,
    primary_document_id="",
):
    """Return state of one document inside a workflow document stage.

    New document stages always keep per-document state under
    state["documents"][document_id]. Legacy single-document stages may keep
    their primary document state directly on the workflow step.
    """
    state = document_step_state(row, step_id)
    documents = state.get("documents")

    if isinstance(documents, dict):
        item = documents.get(document_id)

        if isinstance(item, dict):
            return deepcopy(item)

    # Legacy single-document FormVersion only.
    if (
        primary_document_id
        and document_id == primary_document_id
    ):
        item = _legacy_primary_item(state)
        if "completed" in state:
            item["completed"] = state["completed"]
        return item

    return {}


def ensure_document_item_state(state, document_id, *, primary_document_id=""):
    """Return mutable state for a document, preserving legacy primary state."""
    documents = state.setdefault("documents", {})

    item = documents.get(document_id)
    if isinstance(item, dict):
        return item

    if primary_document_id and document_id == primary_document_id:
        item = _legacy_primary_item(state)
    else:
        item = {}

    documents[document_id] = item
    return item

def required_step_documents(definition, step):
    return [
        document
        for document in step_documents(definition, step)
        if document.get("required", True)
    ]


def document_group_completed(state, definition, step):
    required = required_step_documents(definition, step)

    if not required:
        return bool(step_documents(definition, step))

    documents_state = state.get("documents")
    primary_document_id = str(step.get("document_id") or "")

    if not isinstance(documents_state, dict):
        return bool(
            len(required) == 1
            and required[0].get("id") == primary_document_id
            and state.get("completed")
        )

    for document in required:
        document_id = str(document.get("id") or "")
        item_state = documents_state.get(document_id) or {}

        if item_state.get("completed"):
            continue

        # Compatibility with an already completed legacy primary document.
        if (
            document_id == primary_document_id
            and state.get("completed")
        ):
            continue

        return False

    return True

def requirements_satisfied(state, policy):
    roles = (["participant"] if policy["upload_required"] else []) + (["office"] if policy["office_signature"] else [])
    return bool(state.get("files") and roles and all(all(state.get("signatures", {}).get(f.get("training_key") or "document", {}).get(role) for role in roles) for f in state["files"]))


def document_step_status(row, step):
    state = document_step_state(row, step["id"])
    items = [item for item in (state.get("documents") or {}).values()
             if isinstance(item, dict)]
    if items:
        item_substates = [str(item.get("substate") or "") for item in items]
        substate = next((candidate for candidate in (
            "verification_error", "verification_failed", "failed", "collect_data",
            "signature_review", "generating", "awaiting_office_signature", "ready", "upload",
        ) if candidate in item_substates), "")
        if not substate:
            if all(item.get("completed") for item in items):
                substate = "completed"
            elif any(item.get("uploaded_filename") and not item.get("completed") for item in items):
                substate = "awaiting_office_signature"
            elif any(item.get("generated_filename") for item in items):
                substate = "ready"
            else:
                substate = "upload"
    else:
        substate = state.get("substate", "generating")
    label = (
            step.get("label")
            or step.get("user_label")
            or step.get("admin_label")
            or "Dokument"
        )
    messages = {
        "collect_data": "Uzupełnij dane wymagane do przygotowania deklaracji.",
        "verification_error": "Nie udało się ustalić obecności podpisu. Sprawdź plik PDF i wgraj go ponownie.",
        "generating": "Przygotowujemy dokument.", "ready": "Dokument jest gotowy do pobrania.",
        "awaiting_signature": "Podpisz pobrany dokument elektronicznie.",
        "upload": "Wgraj dokument.", "verifying": "Sprawdzamy, czy dokument zawiera podpis.",
        "verification_failed": "Dokument nie został przyjęty. Podpisz go i wgraj ponownie.",
        "signature_review": PENDING_MESSAGE,
        "awaiting_office_signature": "Dokument oczekuje na podpis urzędu.",
        "participant_signed": "Dokument został podpisany przez uczestnika.",
        "office_signed": "Dokument został podpisany przez urząd.",
        "signed": "Wykryto podpis elektroniczny.", "completed": "Dokument został obsłużony.",
        "failed": "Nie udało się przygotować dokumentu. Spróbuj ponownie.",
    }
    next_actions = {
        "generating": "Poczekaj na przygotowanie dokumentu.",
        "ready": "Pobierz dokument, podpisz go elektronicznie i wgraj podpisany plik.",
        "awaiting_signature": "Pobierz dokument, podpisz go elektronicznie i wgraj podpisany plik.",
        "upload": "Wgraj podpisany dokument.",
        "verifying": "Poczekaj na zakończenie odczytu podpisu PDF.",
        "verification_failed": "Podpisz dokument i wgraj go ponownie.",
    }
    message = messages.get(substate, "Przygotowujemy dokument.")
    if substate in {"verification_failed", "verification_error"}:
        message = VERIFICATION_MESSAGES.get(state.get("verification_result"), message)
    return {
            "title": f"{label} — {DOCUMENT_SUBSTATES.get(substate, 'Przygotowanie dokumentu').lower()}",
            "message": message,
            "next_action": next_actions.get(substate, ""),
            "substate": substate,
            "variant": "danger" if substate in {
                "failed",
                "verification_failed",
                "verification_error",
            } else "info",
        }


def validate_document_step(step, form_config):
    documents = step_documents(form_config, step)
    if not documents:
        return ["Etap dokumentowy musi mieć przypisany co najmniej jeden włączony dokument."]
    errors = []
    if not step.get("next") or step.get("final") or step.get("transitions"):
        errors.append("Złożony etap dokumentowy wymaga jednego kolejnego etapu.")
    if not isinstance(step.get("document_options", {}), dict):
        return [*errors, "Przebieg dokumentu musi być obiektem konfiguracji."]
    waiting_for_collection_selection = False

    for document in documents:
        policy = group_document_policy(step, document)
        if not isinstance(document.get("required", True), bool) or not isinstance(document.get("signature_required", True), bool):
            errors.append(f"Dokument {document['id']} wymaga logicznych ustawień wymagania i podpisu.")
        if any(not isinstance(value, bool) for value in policy.values()):
            errors.append(f"Dokument {document['id']} ma nieprawidłowe ustawienia przebiegu.")
        if policy["participant_signature"] and not policy["upload_required"]:
            errors.append(f"Dokument {document['id']}: podpis uczestnika wymaga uploadu.")
        if policy["office_signature"] and not policy["participant_signature"]:
            errors.append(f"Dokument {document['id']}: podpis urzędu wymaga podpisu uczestnika.")
        if not policy["generate"] and not policy["upload_required"]:
            errors.append(f"Dokument {document['id']} wymaga generowania lub uploadu.")
        if policy["generate"] and not any(document.get(key) for key in
                ("template", "template_html", "builder_document", "template_metadata")):
            errors.append(f"Dokument {document['id']} wymaga szablonu.")
    instructions = step.get("document_instructions", {})
    if not isinstance(instructions, dict) or any(key not in DOCUMENT_SUBSTATES or not isinstance(value, dict) for key, value in instructions.items()):
        errors.append("Instrukcje dokumentu wskazują nieobsługiwany podetap lub mają błędny format.")
    return errors


def default_group_instruction(files, *, needs_data=False):
    """Describe actions available to the participant in the current group state."""
    to_generate = [file for file in files if file.get("required") and file.get("can_generate")]
    to_upload_signed = [file for file in files if file.get("required") and file.get("can_upload")
                        and file.get("signature_required")]
    to_upload_other = [file for file in files if file.get("required") and file.get("can_upload")
                       and not file.get("signature_required")]
    pending_count = len({(file.get("document_id"), file.get("instance"))
                         for file in [*to_generate, *to_upload_signed, *to_upload_other]})
    if needs_data:
        pending_count = max(pending_count, 1)
    if not pending_count:
        if any(file.get("status") == "Oczekuje na podpis urzędu" for file in files):
            return "Dokument oczekuje na podpis urzędu. Nie musisz teraz przesyłać plików."
        return "Wszystkie wymagane czynności dotyczące dokumentów są zakończone."
    noun = ("dokument" if pending_count == 1 else "dokumenty"
            if pending_count % 10 in {2, 3, 4} and pending_count % 100 not in {12, 13, 14}
            else "dokumentów")
    prefix = (f"Na tym etapie wymagany jest {pending_count} {noun}. " if pending_count == 1
              else f"Na tym etapie wymagane są {pending_count} {noun}. ")
    actions = []
    if needs_data:
        actions.append("Uzupełnij dane dokumentu.")
    if to_generate:
        actions.append("Wygeneruj dokument." if len(to_generate) == 1 else "Wygeneruj dokumenty.")
    if to_upload_signed:
        actions.append("Prześlij podpisany dokument." if len(to_upload_signed) == 1 else "Prześlij podpisane dokumenty.")
    if to_upload_other:
        actions.append("Prześlij wymagany załącznik." if len(to_upload_other) == 1 else "Prześlij wymagane załączniki.")
    return prefix + " ".join(actions)


class DocumentWorkflowService:
    def __init__(self, documents):
        self.documents = documents

    def _training_name(self, row, source):
        training_key = str(source.get("training_key") or "").strip()
        if not training_key:
            return ""
        session_factory = getattr(self.repository, "session_factory", None)
        if session_factory and row.get("id"):
            try:
                from models import SubmissionTraining
                with session_factory() as db:
                    training = db.query(SubmissionTraining).filter_by(
                        submission_id=row["id"], training_id=training_key
                    ).one_or_none()
                    if training:
                        snapshot = dict(training.training_snapshot or {})
                        name = str(training.training_name_snapshot or snapshot.get("name") or "").strip()
                        if name:
                            return name
            except Exception:
                logger.warning("training_name_snapshot_lookup_failed", exc_info=True)
        for item in parse_training_snapshots(row.get("selected_trainings")):
            if str(item.get("id") or "") == training_key:
                name = str(item.get("name") or "").strip()
                if name:
                    return name
        return str(source.get("training_name") or source.get("label") or "").strip()

    def _uploaded_training_names(self, row, document_id, source=None):
        if document_id == "declaration":
            return [
                self._training_name(row, {"training_key": item["id"], "training_name": item["name"]})
                for item in parse_training_snapshots(row.get("selected_trainings"))
            ]
        if source:
            name = self._training_name(row, source)
            if name:
                return [name]
        snapshots = parse_training_snapshots(row.get("selected_trainings"))
        if len(snapshots) == 1:
            return [self._training_name(row, {"training_key": snapshots[0]["id"], "training_name": snapshots[0]["name"]})]
        return []

    def _public_file_label(self, row, document, source):
        if str(document.get("id") or "") not in {"agreement", "training_agreement"}:
            name = participant_document_label(document)
            if str(document.get("participant_label") or "").strip():
                instance_label = str(source.get("label") or "").strip()
                generic_label = str(document.get("label") or "").strip()
                return f"{name} — {instance_label}" if instance_label and instance_label not in {name, generic_label} else name
            return str(source.get("label") or name)
        training_name = self._training_name(row, source)
        return f"Umowa - {training_name}" if training_name else "Umowa"

    def training_selection_changed(self, db, submission, definition, field, *, reselected_ids=None):
        """Retire a dependent declaration using the existing revision and signature history."""
        from datetime import datetime, timezone
        from jinja2 import meta, nodes
        from models import SubmissionFile
        from services.training_service import parse_training_snapshots
        selected = {item["id"]: item for item in parse_training_snapshots(submission.selected_trainings)}
        states = deepcopy(submission.document_states or {})
        for step in definition.get("workflow", {}).get("steps", []):
            if not is_document_step(step):
                continue
            collection = next((item for item in step_documents(definition, step)
                               if self._is_collection_document(item)), {})
            if collection.get("repeat_over") != "selected_trainings" and collection.get("generation_mode") != "per_training":
                continue
            state = (states.get("workflow_documents") or {}).get(step["id"])
            if not state:
                continue
            grouped = uses_document_group(definition, step)
            target = (state.get("documents") or {}).get(collection["id"], {}) if grouped else state

            files = {
                file.get("training_key"): file
                for file in target.get("files") or []
            }

            if set(files) == set(selected) and target.get("substate") != "failed" and not reselected_ids:
                continue

            for key in reselected_ids or ():
                (target.get("instances") or {}).pop(key, None)
                files.pop(key, None)

            target["files"] = [
                files.get(key) or {
                    "filename": "",
                    "training_key": key,
                    "label": item["name"],
                }
                for key, item in selected.items()
            ]

            target["completed"] = False
            target["substate"] = "ready"
            target["data_confirmed"] = True

            state["completed"] = False
            state["substate"] = "ready"
            state["status"] = DocumentState.READY.value
        submission.document_states = states
        document = self.documents.get_document_by_id(definition, "declaration")
        if not document:
            return
        declaration_steps = [
            step
            for step in definition.get("workflow", {}).get("steps", [])
            if any(
                item.get("id") == "declaration"
                for item in step_documents(definition, step)
            )
        ]
        declaration_states = []
        for step in declaration_steps:
            state = (
                (states.get("workflow_documents") or {})
                .get(step["id"], {})
            )

            documents_state = state.get("documents") or {}
            item = documents_state.get("declaration")

            # Kompatybilność historycznych FormVersion, które przechowywały
            # pojedynczą deklarację bezpośrednio w stanie etapu.
            if item is None and str(step.get("document_id") or "") == "declaration":
                item = state

            declaration_states.append(item or {})
        if not (str(submission.declaration_generated or "").lower() == "tak"
                or (submission.data_json or {}).get("_signed_declaration_snapshot")
                or any(state.get("files") or state.get("data_confirmed") for state in declaration_states)):
            return
        template_source = str(document.get("template_source") or "").strip().casefold()
        has_template = bool(
            str(document.get("template_html") or "").strip()
            or str(document.get("template") or "").strip()
            or (template_source == "builder" and document.get("builder_document"))
            or (template_source == "docx" and document.get("template_metadata"))
        )
        if not has_template:
            # A training-only form can carry the declaration document container
            # without having a declaration template or generated file to retire.
            return
        template = self.documents.resolve_document_template(document)
        parsed = current_app.jinja_env.parse(template or "")
        references = meta.find_undeclared_variables(parsed)
        training_names = {str(field.get("name") or "selected_trainings"), "selected_trainings",
            "selected_trainings_normalized", "selected_trainings_total", "selected_trainings_total_formatted",
            "all_selected_trainings", "all_selected_trainings_total", "all_selected_trainings_total_formatted"}
        aggregates = {"submission", "data_json", "submission_view", "fields"}
        accesses = list(parsed.find_all((nodes.Getattr, nodes.Getitem)))
        accessed_nodes = {id(node.node) for node in accesses}
        aggregate_use = any(node.name in aggregates and id(node) not in accessed_nodes
                            for node in parsed.find_all(nodes.Name))
        dependent_access = False
        for access in accesses:
            root = access.node
            while isinstance(root, (nodes.Getattr, nodes.Getitem)):
                root = root.node
            if not isinstance(root, nodes.Name) or root.name not in aggregates:
                continue
            key = access.attr if isinstance(access, nodes.Getattr) else access.arg.value if isinstance(access.arg, nodes.Const) else None
            dependent_access |= key is None or key in training_names
        # Whole/dynamic context access can contain training fields; ordinary
        # references such as submission.first_name do not invalidate a signature.
        if not (references.intersection(training_names) or aggregate_use or dependent_access):
            return
        if float(states.get("document_operation_until") or 0) > time.time():
            raise ValueError("Dokument jest już przetwarzany. Odśwież status za chwilę.")
        steps = declaration_steps
        data = dict(submission.data_json or {})
        snapshot = data.pop("_signed_declaration_snapshot", None)
        now = datetime.now(timezone.utc)
        if snapshot:
            data["_declaration_signature_history"] = [*data.get("_declaration_signature_history", []),
                {**snapshot, "invalidated_at": now.isoformat(), "reason": "training_selection_changed"}]
            submission.data_json = data
        affected = False
        for step in steps:
            state = (
                (states.get("workflow_documents") or {})
                .get(step["id"], {})
            )

            documents_state = state.get("documents") or {}
            item = documents_state.get("declaration")

            # Legacy: starsze wersje trzymały stan deklaracji bezpośrednio
            # na poziomie workflow_documents[step_id].
            if item is None and str(step.get("document_id") or "") == "declaration":
                item = state

            item = item or {}

            if (
                not item.get("files")
                and not item.get("data_confirmed")
                and not item.get("generated_filename")
            ):
                continue
            affected = True
            replacement = {"document_id": "declaration", "substate": "collect_data",
                "status": DocumentState.PENDING.value, "data_confirmed": False, "regenerate": True}
            if str(step.get("document_id") or "") == "declaration" and not state.get("documents"):
                # Legacy state pozostawiamy w dotychczasowym formacie.
                state.update(replacement)
            else:
                # Nowy model: zawsze per-document nested state.
                state.setdefault("documents", {})["declaration"] = replacement
        if affected or snapshot or str(submission.declaration_generated or "").lower() == "tak":
            for file in db.query(SubmissionFile).filter(SubmissionFile.submission_id == submission.id,
                    SubmissionFile.document_id == "declaration", SubmissionFile.status != "superseded").all():
                file.status, file.updated_at = "superseded", now
            for key in ("declaration_generated", "declaration_filename", "declaration_signed",
                        "declaration_signed_filename", "declaration_signature_valid", "declaration_signature_type"):
                setattr(submission, key, "")
            submission.declaration_signature_error = "Wybór szkoleń zmienił treść deklaracji. Wygeneruj i podpisz nową deklarację."
            states["declaration"] = DocumentState.PENDING.value
            submission.document_states = states
            if declaration_steps:
                from services.process_service import ProcessStatus
                from services.workflow_state_service import final_outcome_for_status
                step = declaration_steps[0]
                status = str(step.get("status") or ProcessStatus.DECLARATION_WAITING_FOR_SIGNATURE.value)
                submission.workflow_step = submission.workflow_stage = step["id"]
                submission.process_status = status
                submission.final_outcome = final_outcome_for_status(status).value

    @property
    def repository(self):
        return self.documents.submission_repository


    def _resolve_step_document(self, definition, step, document_id=None):
        documents = step_documents(definition, step)

        target_document_id = str(document_id or "").strip()

        if not target_document_id:
            # Legacy single-document FormVersion.
            target_document_id = str(
                step.get("document_id") or ""
            ).strip()

        if not target_document_id:
            raise ValueError("Nie wskazano dokumentu.")

        document = next(
            (
                item
                for item in documents
                if str(item.get("id") or "") == target_document_id
            ),
            None,
        )

        if document is None:
            raise ValueError(
                "Dokument nie jest dostępny na tym etapie."
            )

        return document

    def _current(
        self,
        submission,
        definition,
        expected_step=None,
        *,
        document_id=None,
    ):
        row = self.repository.get_by_id(
            self.documents._submission_id(submission)
        )

        if not row:
            raise ValueError("Nie znaleziono zgłoszenia.")

        current = row.get("workflow_step") or row.get("workflow_stage")

        step = next(
            (
                item
                for item in definition.get("workflow", {}).get("steps", [])
                if item.get("id") == current
            ),
            {},
        )

        if not has_document_workflow(definition, step) or (
            expected_step and current != expected_step
        ):
            raise ValueError("Etap dokumentowy nie jest już aktywny.")

        if not step_documents(definition, step):
            raise ValueError("Etap dokumentowy nie ma przypisanych dokumentów.")

        document = None

        if document_id:
            document = self._resolve_step_document(
                definition,
                step,
                document_id,
            )
        elif step.get("document_id"):
            # Legacy FormVersion.
            document = self._resolve_step_document(
                definition,
                step,
            )

        return row, step, document

    def _claim(self, row, step, *, replaces_audit_operation_id=""):
        from services.observability import declaration_trace

        diagnostic = declaration_trace()
        if diagnostic:
            diagnostic.stage = "claim"
        if not hasattr(self.repository, "claim_document_operation"):
            raise ValueError("Złożone etapy dokumentowe wymagają trwałej bazy metadanych.")
        token = uuid4().hex
        claim_args = {"replaces_audit_operation_id": replaces_audit_operation_id} if replaces_audit_operation_id else {}
        if not self.repository.claim_document_operation(row["submission_id"], step["id"], token, **claim_args):
            raise ValueError("Dokument jest już przetwarzany. Odśwież status za chwilę.")
        if diagnostic:
            diagnostic.stage = "validation"
        return token

    def _finalize_composite_training_agreement(
        self,
        *,
        row,
        step,
        state,
        token,
        instance,
        document_id,
        file_metadata,
        verification,
        submission_updates,
        completed,
    ):
        from sqlalchemy import select
        from models import Form, FormSubmission, SubmissionFile

        with self.repository.session_factory() as db:
            candidate = db.execute(select(FormSubmission).where(
                FormSubmission.submission_id == row["submission_id"]
            )).scalar_one()
            db.execute(select(Form).where(Form.slug == candidate.form_slug).with_for_update()).scalar_one_or_none()
            submission = db.execute(select(FormSubmission).where(
                FormSubmission.id == candidate.id
            ).with_for_update()).scalar_one()
            agreement_file = db.get(SubmissionFile, int(file_metadata.get("id") or 0))
            if agreement_file is None or agreement_file.submission_id != submission.id:
                raise RuntimeError("Nie znaleziono metadanych podpisanej umowy.")
            marker = current_app.extensions["services"].submission_training_service.finalize_composite_agreement_with_required_audit(
                db,
                submission,
                instance,
                agreement_file=agreement_file,
                verification=verification,
                submission_updates=submission_updates,
                operation_token=token,
                audit_log_service=current_app.extensions["services"].audit_log_service,
                step_id=step["id"],
                document_id=document_id,
                document_state=state,
                completed=completed,
            )
            db.commit()
        self._write_required_audit_and_resume(row["submission_id"], marker)
        return marker

    def _finalize_composite_office_agreement(
        self,
        *,
        row,
        step,
        state,
        token,
        instance,
        document_id,
        document_type,
        filename,
        original_filename,
        data,
        storage_path,
        mime_type,
        agreement_number,
        verification,
        completed,
        actor,
    ):
        from sqlalchemy import select
        from models import Form, FormSubmission

        with self.repository.session_factory() as db:
            candidate = db.execute(select(FormSubmission).where(
                FormSubmission.submission_id == row["submission_id"]
            )).scalar_one()
            db.execute(select(Form).where(Form.slug == candidate.form_slug).with_for_update()).scalar_one_or_none()
            submission = db.execute(select(FormSubmission).where(
                FormSubmission.id == candidate.id
            ).with_for_update()).scalar_one()
            agreement_file = self.documents.submission_document_service.add_document_metadata_to_session(
                db,
                submission,
                filename=filename,
                file_bytes=data,
                document_id=document_id,
                document_type=document_type,
                original_filename=original_filename,
                storage_path=storage_path,
                workflow_step_at_upload=step["id"],
                training_key=instance,
                agreement_number=agreement_number,
                mime_type=mime_type,
                signed=True,
                status="signed",
                signature_status=str(verification.get("validation_status") or "present").lower(),
                signature_validation_result=verification,
                uploaded_by_source="office",
            )
            marker = current_app.extensions["services"].submission_training_service.finalize_composite_office_agreement_with_required_audit(
                db,
                submission,
                instance,
                agreement_file=agreement_file,
                verification=verification,
                operation_token=token,
                audit_log_service=current_app.extensions["services"].audit_log_service,
                step_id=step["id"],
                document_id=document_id,
                document_state=state,
                completed=completed,
                actor=dict(actor or {}),
            )
            db.commit()
        self._write_required_audit_and_resume(row["submission_id"], marker)
        return marker

    def _write_required_audit_and_resume(self, submission_id, marker):
        from services.audit_log_service import AuditPendingError

        audit = current_app.extensions["services"].audit_log_service
        try:
            audit.write_pending(marker)
            if not self.repository.mark_required_audit_complete(
                submission_id, str(marker.get("operation_id") or "")
            ):
                raise RuntimeError("Nie znaleziono zgłoszenia podczas zwalniania markera audytu.")
        except Exception as exc:
            logger.error(
                "composite_agreement_required_audit_failed submission_id=%s error_type=%s",
                submission_id,
                type(exc).__name__,
            )
            raise AuditPendingError(
                "Umowa została przyjęta i miejsce zablokowane, ale obowiązkowy audyt oczekuje na ponowienie."
            ) from exc
        continuation = dict(marker.get("continuation") or {})
        continuation["_audit_operation_id"] = str(marker.get("operation_id") or "")
        self.documents.resume_training_agreement_upload(submission_id, continuation)
        if not self.repository.clear_required_audit(
            submission_id, str(marker.get("operation_id") or "")
        ):
            raise AuditPendingError("Nie znaleziono zgłoszenia podczas kończenia kontynuacji audytu.")

    def _save(self, row, step, state, token, substate, event, actor="system", *, field_values=None):
        state["substate"] = substate
        from services.observability import declaration_trace
        diagnostic = declaration_trace()
        previous_stage = diagnostic.stage if diagnostic else ""
        if diagnostic:
            declaration_state = (state.get("documents") or {}).get("declaration") or {}
            diagnostic.document_status = declaration_state.get("substate") or substate
            diagnostic.stage = "workflow_update"
        state["status"] = STATE_CODES.get(substate, DocumentState.PENDING.value)
        if substate == "completed" and not state.get("signature_required", True):
            state["status"] = DocumentState.READY.value
        legacy_document_id = str(step.get("document_id") or "").strip()

        if legacy_document_id and not state.get("documents"):
            # Kompatybilność starego single-document state.
            state["document_id"] = legacy_document_id
        if not self.repository.save_document_step(row["submission_id"], step["id"], state, token, event, actor, field_values=field_values):
            raise ValueError("Etap zmienił się podczas obsługi dokumentu.")
        if diagnostic:
            diagnostic.stage = previous_stage

    def _files(self, row, step, document_id=None):
        target_document_id = str(
            document_id or ""
        ).strip()

        if not target_document_id:
            # Legacy FormVersion.
            target_document_id = str(
                step.get("document_id") or ""
            ).strip()

        if not target_document_id:
            return []

        return [
            file
            for file in self.documents.submission_document_service.list_documents(
                row["submission_id"]
            )
            if file.get("document_id") == target_document_id
            and file.get("workflow_step_at_upload") == step["id"]
            and file.get("status")
            not in {
                "superseded",
                "rejected",
                "rejected_no_capacity",
            }
        ]

    def _document_state(self, row, step, document):
        step_state = document_step_state(row, step["id"])

        item_state = ensure_document_item_state(
            step_state,
            document["id"],
            primary_document_id=str(step.get("document_id") or ""),
        )

        return step_state, item_state

    @staticmethod
    def needs_data(document, state):
        from services.documents.declaration_template_context_service import declaration_document_fields

        fields = document.get("fields") or []
        if document.get("id") == "declaration":
            fields = declaration_document_fields(fields)
        return (any(f.get("name") and f.get("type") not in {"section", "static_text"} for f in fields)
                and not state.get("data_confirmed") and not state.get("completed")
                and not any(state.get("signatures", {}).values()))

    def save_fields(self, submission, definition, step_id, form_data, *, document_id=None, generate=True,):
        row, step, document = self._current(
            submission,
            definition,
            step_id,
            document_id=document_id,
        )

        if document is None:
            raise ValueError(
                "Nie wskazano dokumentu do zapisania danych."
            )

        token = self._claim(row, step)

        try:
            row = self.repository.get_by_id(row["submission_id"])
            step_state = document_step_state(row, step_id)

            state = ensure_document_item_state(
                step_state,
                document["id"],
                primary_document_id=str(step.get("document_id") or ""),
            )

            if (
                state.get("completed")
                or state.get("uploaded_filename")
                or state.get("office_filename")
                or (
                    state.get("data_confirmed")
                    and (
                        state.get("files")
                        or state.get("generated_filename")
                    )
                )
                or any(state.get("signatures", {}).values())
            ):
                raise ValueError(
                    "Dane wygenerowanego dokumentu są zablokowane. "
                    "Zmiana wymaga korekty dokumentu."
                )

            flow, data = current_app.extensions[
                "services"
            ].declaration_flow_service.validate_document_fields(
                document,
                row,
                form_data,
                self.repository,
            )

            if not flow.success:
                return flow

            current_app.extensions[
                "services"
            ].declaration_flow_service.save_document_training_selection(
                document,
                row,
                form_data,
                current_app.extensions["services"],
            )

            saved_row = self.repository.get_by_id(row["submission_id"])

            for field in flow.declaration_definition["fields"]:
                if field.get("type") == "training_selection":
                    data[field["name"]] = (
                        saved_row.get("selected_trainings") or "[]"
                    )

            state["data_confirmed"] = generate

            if generate:
                state["data_sha256"] = sha256(
                    json.dumps(
                        data,
                        sort_keys=True,
                        ensure_ascii=False,
                    ).encode()
                ).hexdigest()

                for file in self._files(
                    row,
                    step,
                    document["id"],
                ):
                    if not file.get("signed"):
                        state["minimum_file_id"] = max(
                            int(state.get("minimum_file_id") or 0),
                            int(file.get("id") or 0),
                        )
                        if not self.repository.record_file(
                            row["submission_id"],
                            {**file, "status": "superseded"},
                        ):
                            raise RuntimeError(
                                "Nie udało się zastąpić poprzedniej wersji dokumentu."
                            )

                state.pop("generated_filename", None)
                state["regenerate"] = True

            state["substate"] = "collect_data"

            self._save(
                row,
                step,
                step_state,
                token,
                "collect_data",
                "DOCUMENT_FIELDS_SAVED",
                "participant",
                field_values=data,
            )

        finally:
            self.repository.release_document_operation(
                row["submission_id"],
                token,
            )

        qualification = current_app.extensions["services"].submission_service.evaluate_saved_document(
            row["submission_id"], definition, document["id"],
        )
        if any(item.get("failure_action") in {"auto_reject", "officer_decision"}
               for item in qualification.get("failed_conditions") or []):
            return flow

        if generate:
            self.documents.workflow_service.run_automatic_steps(
                self.repository.get_by_id(row["submission_id"]),
                definition,
            )

        return flow

    @staticmethod
    def _group_satisfied(state, documents, step):
        items = state.get("documents") or {}
        return bool(documents) and all(
            not document.get("required", True) or bool((items.get(document["id"]) or {}).get("completed"))
            for document in documents
        )

    @staticmethod
    def _is_collection_document(document):
        return bool(document.get("repeat_over") or document.get("generation_mode") == "per_training")

    def _prepare_group_collection(self, row, step, definition, document, item, policy):
        collection_field = document.get("repeat_over") or "selected_trainings"
        if policy["generate"]:
            records = self.documents.generate_documents_for_collection(
                row, definition, document["id"], collection_field,
                document.get("repeat_item_alias") or "training")
            if document["id"] in {"agreement", "training_agreement"} and getattr(self.repository, "session_factory", None):
                from sqlalchemy import select
                from models import FormSubmission, SubmissionTraining
                with self.repository.session_factory() as db:
                    submission = db.execute(select(FormSubmission).where(
                        FormSubmission.submission_id == row["submission_id"])).scalar_one_or_none()
                    if submission is not None and db.query(SubmissionTraining.id).filter(
                        SubmissionTraining.submission_id == submission.id).first():
                        current_app.extensions["services"].submission_training_service.associate_generated_agreements(
                            db, submission, records, update_process_status=False)
                        db.commit()
        else:
            records = [{"id": source["id"], "training_name": source.get("name") or source["id"],
                        "filename": ""} for source in parse_training_snapshots(row.get(collection_field))]
        if not records:
            raise ValueError("Brak danych wymaganych do wygenerowania dokumentu.")
        instances = item.setdefault("instances", {})
        item["files"] = []
        for record in records:
            key = str(record.get("id") or record.get("training_id") or "")
            if not key:
                raise ValueError("Dokument szkolenia nie ma identyfikatora.")
            source = instances.setdefault(key, {})
            source["generated_filename"] = record.get("filename") or ""
            if not policy["upload_required"] and not policy["office_signature"]:
                source["completed"] = True
            item["files"].append({"training_key": key, "filename": source["generated_filename"],
                                  "label": record.get("training_name") or record.get("name") or key})
        item["generated_filename"] = item["files"][0]["filename"]
        item["completed"] = all(instances[file["training_key"]].get("completed") for file in item["files"])
        item["substate"] = "completed" if item["completed"] else "ready" if policy["generate"] else "upload"
        item.pop("regenerate", None)
        return records

    def _start_group(self, row, step, definition, *, replaces_audit_operation_id=""):
        documents = step_documents(definition, step)
        token = self._claim(row, step, replaces_audit_operation_id=replaces_audit_operation_id)
        context_token = self.documents._document_operation_token.set(token)
        try:
            row = self.repository.get_by_id(row["submission_id"])
            state = document_step_state(row, step["id"])
            for document in documents:
                ensure_document_item_state(state, document["id"],
                    primary_document_id=str(step.get("document_id") or ""))
            if state.get("completed"):
                if self._group_satisfied(state, documents, step):
                    return True
                state["completed"] = False
            items = state["documents"]
            for document in documents:
                item = items[document["id"]]
                policy = group_document_policy(step, document)
                existing = [file for file in self.documents.submission_document_service.list_documents(row["submission_id"])
                            if file.get("document_id") == document["id"] and file.get("workflow_step_at_upload") == step["id"]
                            and int(file.get("id") or 0) > int(item.get("minimum_file_id") or 0)
                            and file.get("status") not in {"superseded", "rejected", "rejected_no_capacity"}]
                if item.get("completed") and existing:
                    continue
                if item.get("completed") and not existing:
                    item.pop("completed", None)
                    item.pop("generated_filename", None)
                if self.needs_data(document, item):
                    item["substate"] = "collect_data"
                    continue
                if self._is_collection_document(document):
                    collection_field = document.get("repeat_over") or "selected_trainings"

                    if not parse_training_snapshots(row.get(collection_field)):
                        item["files"] = []
                        item.pop("generated_filename", None)
                        item["completed"] = False
                        item["substate"] = "ready"
                        continue

                    try:
                        self._prepare_group_collection(
                            row,
                            step,
                            definition,
                            document,
                            item,
                            policy,
                        )
                    except Exception:
                        item["substate"] = "failed"
                        item["data_confirmed"] = False
                        self._save(
                            row,
                            step,
                            state,
                            token,
                            "failed",
                            "DOCUMENT_GENERATION_FAILED",
                        )
                        raise

                    continue
                signed = next((file for file in reversed(existing) if file.get("signed")), None)
                if signed:
                    item.update(uploaded_filename=signed["filename"],
                                completed=not policy["office_signature"])
                    item["substate"] = "awaiting_office_signature" if policy["office_signature"] else "completed"
                    continue
                if item.get("generated_filename") and any(file.get("filename") == item["generated_filename"]
                    for file in existing):
                    continue
                item.pop("generated_filename", None)
                if not policy["generate"]:
                    item["substate"] = "upload"
                    continue
                generated = next((file for file in reversed(existing) if file.get("status") == "generated"), None)
                if not generated:
                    try:
                        generated = self.documents.generate_document(row, definition, document["id"])
                    except Exception:
                        item["substate"] = "failed"
                        item["data_confirmed"] = False
                        self._save(row, step, state, token, "failed", "DOCUMENT_GENERATION_FAILED")
                        raise
                item["generated_filename"] = generated["filename"]
                item["substate"] = "ready"
                item.pop("regenerate", None)
                if not policy["upload_required"] and not policy["office_signature"]:
                    item["completed"] = True
                    item["substate"] = "completed"
            state["signature_required"] = any(group_document_policy(step, item)["participant_signature"] for item in documents)
            if self._group_satisfied(state, documents, step):
                self._complete(row, step, state, token)
                return True
            self._save(row, step, state, token, "upload", "DOCUMENT_GROUP_READY")
            return False
        finally:
            self.documents._document_operation_token.reset(context_token)
            self.repository.release_document_operation(row["submission_id"], token)

    def generate_group_document(self, submission, definition, step_id, document_id):
        row, step, document = self._current(submission, definition, step_id, document_id=document_id)
        if not uses_document_group(definition, step) or not group_document_policy(step, document)["generate"]:
            raise ValueError("Generowanie tego dokumentu jest wyłączone.")
        token = self._claim(row, step)
        context_token = self.documents._document_operation_token.set(token)
        try:
            row = self.repository.get_by_id(row["submission_id"])
            state = document_step_state(row, step_id)
            item = ensure_document_item_state(state, document_id,
                primary_document_id=str(step.get("document_id") or ""))
            if state.get("completed") or item.get("completed"):
                raise ValueError("Dokument został już ukończony.")
            if self.needs_data(document, item):
                raise ValueError("Najpierw uzupełnij dane dokumentu.")
            if not self._is_collection_document(document) and (item.get("uploaded_filename") or
                    any(file.get("signed") for file in self._files(row, step, document_id))):
                raise ValueError("Podpisany dokument jest już zapisany.")
            policy = group_document_policy(step, document)
            try:
                if self._is_collection_document(document):
                    records = self._prepare_group_collection(row, step, definition, document, item, policy)
                    existing = {"filename": records[0]["filename"], "document_id": document_id}
                else:
                    existing = next((file for file in reversed(self._files(row, step, document_id))
                                     if file.get("status") == "generated" and
                                     int(file.get("id") or 0) > int(item.get("minimum_file_id") or 0)), None)
                    if not existing:
                        existing = self.documents.generate_document(row, definition, document_id)
                    item["generated_filename"] = existing["filename"]
                    item["substate"] = "ready"
                    item.pop("regenerate", None)
                    if not policy["upload_required"] and not policy["office_signature"]:
                        item["completed"] = True
                        item["substate"] = "completed"
            except Exception:
                item["substate"] = "failed"
                item["data_confirmed"] = False
                self._save(row, step, state, token, "failed", "DOCUMENT_GENERATION_FAILED")
                raise
            if self._group_satisfied(state, step_documents(definition, step), step):
                self._complete(row, step, state, token)
                completed = True
            else:
                self._save(row, step, state, token, "upload", "DOCUMENT_GROUP_FILE_GENERATED", "participant")
                completed = False
        finally:
            self.documents._document_operation_token.reset(context_token)
            self.repository.release_document_operation(row["submission_id"], token)
        if completed:
            self.documents.workflow_service.advance_after_action(self.repository.get_by_id(row["submission_id"]), definition)
        return existing

    def _verify_upload_signature(
        self, row, data, filename, storage_path,
        signature_required, *, office_target=None, uploaded_file=None, source_check=None,
    ):
        """Check the signature, its document and storage integrity."""
        verification = {}
        outcome = "SIGNATURE_PRESENT"
        verification_message = "Dokument został przyjęty."

        if signature_required:
            signature_outcome = "VERIFICATION_ERROR"
            signature_valid = False

            document_status = "SKIPPED"
            document_reason_code = "NOT_REQUIRED"

            try:
                verification = dict(
                    current_app.extensions[
                        "services"
                    ].document_signing_service.verify_stored_pdf(
                        data,
                        current_app.config["TEMP_DIR"],
                        storage=self.documents.storage,
                        slug=row["form_slug"],
                        filename=filename,
                        storage_path=storage_path,
                    )
                )

                signature_outcome = finish_verification(
                    verification,
                    uploaded_file=uploaded_file,
                    source_check=source_check
                    if verification.get("storage_status") != "ERROR"
                    and current_app.config.get("DOCUMENT_SOURCE_MATCH_REQUIRED", True) else None,
                )
                document_status = verification.get("document_validation_status", document_status)
                document_reason_code = verification.get("document_reason_code", document_reason_code)
                signature_valid = (signature_outcome == "SIGNATURE_PRESENT"
                                   and verification.get("storage_status", "VERIFIED") == "VERIFIED")
                if verification.get("storage_status") == "ERROR":
                    signature_outcome = "VERIFICATION_ERROR"
                    verification["storage_failure"] = verification.get("storage_reason_code")

            except Exception:
                verification = dict(verification or {})
                verification["reason_code"] = "VERIFIER_EXCEPTION"

            verification.setdefault("source_revision_match", None)

            if office_target is not None:
                verification["source_file_id"] = office_target.get("uploaded_file_id")


            if office_target is not None:
                for index, signature in enumerate(
                    verification.get("signatures") or [], start=1
                ):
                    current_app.logger.info(
                        "office_signature_diagnostic "
                        "index=%s type=%s field=%s "
                        "accepted=%s integrity=%s crypto=%s "
                        "trusted=%s docmdp=%s warning=%s",
                        index,
                        signature.get("signature_type"),
                        signature.get("field_name"),
                        signature.get("accepted"),
                        signature.get("integrity_ok"),
                        signature.get("cryptographically_valid"),
                        signature.get("trusted"),
                        signature.get("docmdp_ok"),
                        signature.get("warning"),
                    )
            verification["signature_result_code"] = signature_outcome
            verification["document_validation_status"] = document_status
            verification["document_reason_code"] = document_reason_code

            if not signature_valid:
                outcome = signature_outcome
                verification["reason_code"] = (
                    verification.get("reason_code")
                    or signature_outcome
                )

            else:
                outcome = "SIGNATURE_PRESENT"
                if verification.get("source_revision_match") is not False:
                    verification["reason_code"] = "OK"

            verification_message = _signature_document_message(
                signature_valid=signature_valid,
                signature_outcome=signature_outcome,
                document_status=document_status,
                verification=verification,
            )
        return verification, outcome, verification_message

    def _source_check(self, row, data, target, *, signer, document_id, step_id, instance):
        """Compare the signed file with the one handed over for signing, if the system knows it."""
        if signer == "office" and target.get("uploaded_filename"):
            return lambda: self.documents.compare_office_signed_revision(
                row, target["uploaded_filename"], data, document_id=document_id, step_id=step_id,
                training_key=instance, source_file_id=target.get("uploaded_file_id"))
        source = target.get("generated_filename")
        if not source:
            return None
        return lambda: self.documents.compare_signed_revision(row, source, data, signed=False)

    def reopen_after_signature_review(self, submission, definition, file, reason):
        """Let the signer upload again after an officer refused the held file."""
        step_id = file["workflow_step_at_upload"]
        try:
            row, step, _ = self._current(submission, definition, step_id)
        except ValueError:
            return  # The step is over; there is nothing to reopen.
        token = self._claim(row, step)
        try:
            state = document_step_state(self.repository.get_by_id(row["submission_id"]), step_id)
            item = ensure_document_item_state(
                state, file["document_id"], primary_document_id=str(step.get("document_id") or ""))
            target = (item.get("instances") or {}).get(file["training_key"]) if file["training_key"] else item
            if target is None or target.get("substate") != "signature_review":
                return
            target.update(
                substate="verification_failed", verification_result="SIGNATURE_REVIEW_REJECTED",
                verification_message=f"{REJECTED_MESSAGE} Powód: {reason}")
            self._save(row, step, state, token, "verification_failed", "SIGNATURE_REVIEW_REJECTED", "office")
        finally:
            self.repository.release_document_operation(row["submission_id"], token)

    def _upload_group(
        self,
        submission,
        definition,
        step_id,
        uploaded_file,
        document_id,
        signer="participant",
        instance="",
        actor=None,
    ):
        if not uploaded_file or not uploaded_file.filename:
            raise ValueError("Wybierz plik dokumentu.")
        if signer == "office":
            self.documents.recover_office_source_metadata_audit(
                self.documents._submission_id(submission))
        current = self.repository.get_by_id(
            self.documents._submission_id(submission)
        )
        configured_step = next(
            (
                candidate
                for candidate in definition.get("workflow", {}).get("steps", [])
                if candidate.get("id") == step_id
            ),
            {},
        )
        requested_document_id = str(
            document_id or configured_step.get("document_id") or ""
        ).strip()
        if current and (current.get("workflow_step") or current.get("workflow_stage")) != step_id:
            document = self._resolve_step_document(
                definition,
                configured_step,
                requested_document_id,
            )
            state = document_step_state(current, step_id)
            item = document_item_state(
                current,
                step_id,
                document["id"],
                primary_document_id=str(configured_step.get("document_id") or ""),
            )
            target = (
                (item.get("instances") or {}).get(instance, {})
                if self._is_collection_document(document)
                else item
            )
            if state.get("completed") and target.get("completed"):
                accepted_filename = (
                    target.get("office_filename")
                    if signer == "office"
                    else target.get("uploaded_filename")
                )
                data = uploaded_file.read()
                metadata = self.documents.submission_document_service.list_documents(
                    current["submission_id"]
                )
                if any(
                    file.get("filename") == accepted_filename
                    and file.get("checksum_sha256") == sha256(data).hexdigest()
                    for file in metadata
                ):
                    return {
                        "is_valid": True,
                        "completed": True,
                        "result": "SIGNATURE_PRESENT",
                        "message": VERIFICATION_MESSAGES["SIGNATURE_PRESENT"],
                    }
            raise ValueError("Etap dokumentowy nie jest już aktywny.")
        row, step, _ = self._current(
            submission,
            definition,
            step_id,
        )

        document_id = str(document_id or "").strip()

        if not document_id:
            # Legacy single-document FormVersion.
            document_id = str(step.get("document_id") or "").strip()

        if not document_id:
            raise ValueError("Nie wskazano dokumentu.")

        document = self._resolve_step_document(
            definition,
            step,
            document_id,
        )
        documents = step_documents(definition, step)
        collection = self._is_collection_document(document)
        if collection and not instance or not collection and instance:
            raise ValueError("Wskaż właściwy dokument szkolenia.")
        policy = group_document_policy(step, document)
        if signer not in {"participant", "office"} or not (policy["office_signature"] if signer == "office" else policy["upload_required"]):
            raise ValueError("Wgrywanie tego dokumentu jest wyłączone.")
        token = self._claim(row, step)
        completed = False
        try:
            state = document_step_state(self.repository.get_by_id(row["submission_id"]), step_id)
            if state.get("completed"):
                raise ValueError("Etap dokumentowy został już zakończony.")
            item = ensure_document_item_state(
                state,
                document_id,
                primary_document_id=str(step.get("document_id") or ""),
            )
            source = next((file for file in item.get("files") or [] if file.get("training_key") == instance), None) if collection else None
            if collection and not source:
                raise ValueError("Dokument nie należy do wybranego szkolenia.")
            target = item.setdefault("instances", {}).setdefault(instance, {}) if collection else item
            if signer == "participant" and policy["generate"] and not target.get("generated_filename"):
                raise ValueError("Najpierw wygeneruj dokument do podpisu.")
            office_source = target.get("uploaded_filename") or (
                target.get("generated_filename") if not policy["upload_required"] else "")
            if target.get("completed") or signer == "office" and (not office_source or target.get("office_filename")):
                raise ValueError("Ten dokument został już przyjęty.")
            metadata = self.documents.submission_document_service.list_documents(row["submission_id"])
            if review_of(uploaded_file) is None and has_pending_review(
                metadata, document_id=document_id, training_key=instance, signer=signer,
            ):
                raise ValueError(ALREADY_PENDING_MESSAGE)
            data = uploaded_file.read()
            existing_signed = next((file for file in reversed(metadata)
                if signer == "participant" and file.get("document_id") == document_id and file.get("workflow_step_at_upload") == step_id
                   and (not collection or file.get("training_key") == instance)
                   and int(file.get("id") or 0) > int(item.get("minimum_file_id") or 0)
                   and file.get("signed") and file.get("status") == "signed"), None)
            if existing_signed:
                if existing_signed.get("checksum_sha256") != sha256(data).hexdigest():
                    raise ValueError("Podpisany dokument jest już zapisany.")
                target.update(
                    uploaded_filename=existing_signed["filename"],
                    uploaded_file_id=existing_signed["id"],
                    completed=not policy["office_signature"],
                    substate=("awaiting_office_signature" if policy["office_signature"] else "completed"),
                )
                if collection:
                    item["completed"] = bool(item.get("files")) and all(
                        (item.get("instances") or {}).get(file["training_key"], {}).get("completed")
                        for file in item["files"])
                completed = self._group_satisfied(state, documents, step)
                if (
                    signer == "participant"
                    and collection
                    and document_id in {"agreement", "training_agreement"}
                    and policy["participant_signature"]
                ):
                    state["substate"] = "completed" if completed else "upload"
                    state["status"] = STATE_CODES.get(
                        state["substate"], DocumentState.PENDING.value
                    )
                    if completed:
                        state["completed"] = True
                    verification = dict(existing_signed.get("signature_validation_result") or {})
                    updates = self.documents.composite_participant_signature_updates(
                        row,
                        {**step, "document_id": document_id},
                        data,
                        existing_signed["filename"],
                        instance,
                        verification,
                    )
                    self._finalize_composite_training_agreement(
                        row=row,
                        step=step,
                        state=state,
                        token=token,
                        instance=instance,
                        document_id=document_id,
                        file_metadata=existing_signed,
                        verification=verification,
                        submission_updates=updates,
                        completed=completed,
                    )
                    token = None
                    return {
                        "is_valid": True,
                        "completed": completed,
                        "result": "SIGNATURE_PRESENT",
                        "message": "Dokument został przyjęty.",
                    }
                if completed:
                    self._complete(row, step, state, token)
                else:
                    self._save(row, step, state, token, target["substate"], "DOCUMENT_GROUP_FILE_RECOVERED", signer)
                self.repository.release_document_operation(row["submission_id"], token)
                token = None
                if completed:
                    self.documents.workflow_service.advance_after_action(
                        self.repository.get_by_id(row["submission_id"]), definition)
                return {"is_valid": True, "completed": completed, "result": "SIGNATURE_PRESENT",
                        "message": "Dokument został przyjęty."}
            requires_signature = bool(policy[f"{signer}_signature"])
            validate_pdf_upload(uploaded_file.filename, data, uploaded_file.mimetype)
            mime_type = "application/pdf"
            extension = "pdf"
            digest = sha256(data).hexdigest()
            step_key = sha256(step_id.encode("utf-8")).hexdigest()[:12]
            document_key = sha256(document_id.encode("utf-8")).hexdigest()[:12]
            atomic_office_candidate = bool(
                signer == "office"
                and collection
                and document_id in {"agreement", "training_agreement"}
                and requires_signature
                and current_app.config.get("DATABASE_URL")
            )
            filename_suffix = "" if atomic_office_candidate else f"-{uuid4().hex[:8]}"
            instance_key = f"-{sha256(str(instance).encode('utf-8')).hexdigest()[:12]}" if atomic_office_candidate else ""
            filename = f"{row['submission_id']}-{step_key}-{document_key}-{signer}{instance_key}-{digest[:16]}{filename_suffix}.{extension}"
            if atomic_office_candidate and any(
                file.get("filename") == filename and file.get("status") == "rejected"
                for file in metadata
            ):
                filename = f"{row['submission_id']}-{step_key}-{document_key}-{signer}{instance_key}-{digest[:16]}-{uuid4().hex[:8]}.{extension}"
            if signer == "participant":
                filename = build_uploaded_document_filename(
                    row, document_id,
                    self._uploaded_training_names(row, document_id, source),
                )
            try:
                pdf_write = self.documents.document_storage_service.save_pdf_recoverable(storage=self.documents.storage,
                    slug=row["form_slug"], filename=filename, document_bytes=data,
                    document_type=self.documents._storage_document_type(document_id),
                    signed=requires_signature, unique=signer == "participant")
                filename = pdf_write.filename
                storage_path = pdf_write.storage_path
            except Exception:
                target["verification_result"] = "VERIFICATION_ERROR"
                target["substate"] = "verification_error"
                self._save(row, step, state, token, "verification_error", "DOCUMENT_STORAGE_FAILED", signer)
                return {"is_valid": False, "completed": False, "result": "VERIFICATION_ERROR",
                        "message": VERIFICATION_MESSAGES["VERIFICATION_ERROR"]}
            verification, outcome, verification_message = self._verify_upload_signature(
                row, data, filename, storage_path,
                requires_signature,
                office_target=target if signer == "office" else None,
                uploaded_file=uploaded_file,
                source_check=self._source_check(
                    row, data, target, signer=signer, document_id=document_id, step_id=step_id, instance=instance),
            )
            accepted = outcome == "SIGNATURE_PRESENT"
            held = outcome == REVIEW_OUTCOME
            verification["result_code"] = outcome
            if held:
                verification["manual_review"] = pending_review("workflow")
            coordinated_training_upload = bool(
                accepted
                and signer == "participant"
                and collection
                and document_id in {"agreement", "training_agreement"}
                and requires_signature
                and current_app.config.get("DATABASE_URL")
            )
            coordinated_office_upload = bool(accepted and atomic_office_candidate)
            document_type = self.documents.workflow_upload_metadata_type(
                document_id, signer=signer, signed=requires_signature
            )
            agreement_number = next((file.get("agreement_number") or "" for file in metadata
                if file.get("filename") == target.get("generated_filename")), "")
            recorded = True
            if not coordinated_office_upload:
                recorded = self.documents.submission_document_service.record_document_metadata(
                    submission_id=row["submission_id"], form_slug=row["form_slug"], filename=filename,
                    file_bytes=data, document_id=document_id, document_type=document_type,
                    original_filename=uploaded_file.filename, storage_path=storage_path,
                    workflow_step_at_upload=step_id, training_key=instance,
                    agreement_number=agreement_number, mime_type=mime_type,
                    signed=bool(accepted and requires_signature),
                    status="signed" if accepted and requires_signature else "uploaded" if accepted else "rejected",
                    signature_status=PENDING_SIGNATURE_STATUS if held else str(
                        verification.get("validation_status") or "not_required").lower(),
                    signature_validation_result=verification, uploaded_by_source=signer,
                    dispatch_notification=not coordinated_training_upload and review_of(uploaded_file) is None)
            if not recorded:
                try:
                    self.documents.document_storage_service.rollback_pdf_write(
                        storage=self.documents.storage,
                        receipt=pdf_write,
                    )
                except Exception:
                    current_app.logger.exception(
                        "document_storage_rollback_failed submission_id=%s document_id=%s",
                        row["submission_id"],
                        document_id,
                    )
                target["verification_result"] = "VERIFICATION_ERROR"
                target["substate"] = "verification_error"
                self._save(row, step, state, token, "verification_error", "DOCUMENT_METADATA_FAILED", signer)
                return {"is_valid": False, "completed": False, "result": "VERIFICATION_ERROR",
                        "message": VERIFICATION_MESSAGES["VERIFICATION_ERROR"]}
            current_app.logger.info(
                "signature_verification_result submission_id=%s document_id=%s result=%s reason_code=%s "
                "detected_signature_type=%s verifier_backend=%s provider_allowed=%s signature_count=%s "
                "cryptographic_valid=%s document_integrity_valid=%s certificate_chain_valid=%s timestamp_valid=%s "
                "byte_range_valid=%s signed_revision_length=%s pdf_total_length=%s "
                "incremental_updates_detected=%s incremental_updates_allowed=%s "
                "source_revision_match=%s backend_disagreement=%s",
                row["submission_id"], document_id, outcome,
                verification.get("reason_code") or outcome,
                verification.get("detected_signature_type") or verification.get("signature_type"),
                verification.get("verifier_backend"), verification.get("provider_allowed"),
                verification.get("signature_count"), verification.get("cryptographic_valid"),
                verification.get("document_integrity_valid"), verification.get("certificate_chain_valid"),
                verification.get("timestamp_valid"),
                verification.get("byte_range_valid"), verification.get("signed_revision_length"),
                verification.get("pdf_total_length"), verification.get("incremental_updates_detected"),
                verification.get("incremental_updates_allowed"), verification.get("source_revision_match"),
                verification.get("backend_disagreement"),
            )
            if not accepted:
                target["verification_result"] = outcome
                target["verification_message"] = verification_message
                target["substate"] = (
                    "signature_review"
                    if held
                    else "verification_error"
                    if outcome == "VERIFICATION_ERROR"
                    else "verification_failed"
                )
                self._save(
                    row,
                    step,
                    state,
                    token,
                    target["substate"],
                    "SIGNATURE_REVIEW_REQUIRED" if held else "SIGNATURE_VERIFICATION_FAILED",
                    signer,
                )
                return {
                    "is_valid": False,
                    "pending_review": held,
                    "completed": False,
                    "result": outcome,
                    "message": verification_message,
                }

            target.pop("verification_result", None)
            target.pop("verification_message", None)
            if signer == "office":
                target.update(office_filename=filename, completed=True)
                target["substate"] = "completed"
            else:
                target.update(uploaded_filename=filename, completed=not policy["office_signature"])
                signed_record = next((file for file in reversed(
                    self.documents.submission_document_service.list_documents(row["submission_id"]))
                    if file.get("filename") == filename
                    and file.get("document_id") == document_id
                    and file.get("workflow_step_at_upload") == step_id
                    and str(file.get("training_key") or "") == str(instance or "")
                    and file.get("uploaded_by_source") == "participant"
                    and file.get("status") == "signed"), None)
                if signed_record:
                    target["uploaded_file_id"] = signed_record["id"]
                target["substate"] = "awaiting_office_signature" if policy["office_signature"] else "completed"
            if collection:
                item["completed"] = bool(item.get("files")) and all(
                    (item.get("instances") or {}).get(file["training_key"], {}).get("completed")
                    for file in item["files"])
            completed = self._group_satisfied(state, documents, step)
            if coordinated_training_upload:
                state["substate"] = "completed" if completed else "upload"
                state["status"] = STATE_CODES.get(
                    state["substate"], DocumentState.PENDING.value
                )
                if completed:
                    state["completed"] = True
                file_metadata = next(
                    (
                        file
                        for file in reversed(
                            self.documents.submission_document_service.list_documents(row["submission_id"])
                        )
                        if file.get("filename") == filename
                        and file.get("document_id") == document_id
                        and file.get("training_key") == instance
                        and file.get("signed")
                    ),
                    None,
                )
                if file_metadata is None:
                    raise RuntimeError("Nie znaleziono zapisanych metadanych podpisanej umowy.")
                updates = self.documents.composite_participant_signature_updates(
                    row,
                    {**step, "document_id": document_id},
                    data,
                    filename,
                    instance,
                    verification,
                )
                self._finalize_composite_training_agreement(
                    row=row,
                    step=step,
                    state=state,
                    token=token,
                    instance=instance,
                    document_id=document_id,
                    file_metadata=file_metadata,
                    verification=verification,
                    submission_updates=updates,
                    completed=completed,
                )
                token = None
            elif coordinated_office_upload:
                state["substate"] = "completed" if completed else "upload"
                state["status"] = STATE_CODES.get(
                    state["substate"], DocumentState.PENDING.value
                )
                if completed:
                    state["completed"] = True
                self._finalize_composite_office_agreement(
                    row=row,
                    step=step,
                    state=state,
                    token=token,
                    instance=instance,
                    document_id=document_id,
                    document_type=document_type,
                    filename=filename,
                    original_filename=uploaded_file.filename,
                    data=data,
                    storage_path=storage_path,
                    mime_type=mime_type,
                    agreement_number=agreement_number,
                    verification=verification,
                    completed=completed,
                    actor=actor,
                )
                token = None
            else:
                if signer == "participant" and requires_signature and document_id in {"declaration", "agreement", "training_agreement"}:
                    self.documents.record_composite_participant_signature(
                        row, {**step, "document_id": document_id}, data, filename, instance, verification
                    )
                if signer == "office":
                    self.documents.record_composite_office_signature(
                        row, {**step, "document_id": document_id}, filename, instance
                    )
                if completed:
                    self._complete(row, step, state, token)
                else:
                    self._save(row, step, state, token, "upload", "DOCUMENT_GROUP_FILE_ACCEPTED", signer)
        finally:
            if token:
                self.repository.release_document_operation(row["submission_id"], token)
        if completed and not coordinated_training_upload and not coordinated_office_upload:
            self.documents.workflow_service.advance_after_action(self.repository.get_by_id(row["submission_id"]), definition)
        return {
            "is_valid": True,
            "completed": completed,
            "result": "SIGNATURE_PRESENT",
            "message": verification_message,
        }

    def _download_group(self, row, step, definition, filename, signer="participant", document_id=None):
        documents = step_documents(definition, step)

        for document in documents:
            if document_id and document["id"] != document_id:
                continue
            item = document_item_state(
                row,
                step["id"],
                document["id"],
                primary_document_id=str(step.get("document_id") or ""),
            )
            if self.needs_data(document, item):
                continue
            allowed_names = {item.get("generated_filename"), item.get("uploaded_filename"), item.get("office_filename")}
            for instance in (item.get("instances") or {}).values():
                allowed_names.update({instance.get("generated_filename"), instance.get("uploaded_filename"),
                                      instance.get("office_filename")})
            if filename not in allowed_names:
                continue
            if signer == "participant" and not group_document_policy(step, document)["download"]:
                break
            metadata = self.documents.submission_document_service.list_documents(row["submission_id"])
            file = next((file for file in metadata if file.get("filename") == filename
                         and file.get("document_id") == document["id"]
                         and file.get("workflow_step_at_upload") == step["id"]
                          and file.get("status") not in {"superseded", "rejected", "rejected_no_capacity"}), None)
            if file:
                content = self.documents.document_storage_service.read_document_bytes(
                    storage=self.documents.storage, slug=row["form_slug"], filename=filename,
                    metadata=file, submission_id=row["submission_id"], strict_metadata=True)
                if ((row.get("workflow_step") or row.get("workflow_stage")) == step["id"]
                        and signer == "participant"
                        and group_document_policy(step, document)["upload_required"]
                        and item.get("substate") == "ready"):
                    token = self._claim(row, step)
                    try:
                        fresh = document_step_state(self.repository.get_by_id(row["submission_id"]), step["id"])
                        current_item = ensure_document_item_state(fresh, document["id"],
                            primary_document_id=str(step.get("document_id") or ""))
                        current_item["substate"] = "awaiting_signature"
                        self._save(row, step, fresh, token, "awaiting_signature", "DOCUMENT_DOWNLOADED", "participant")
                    finally:
                        self.repository.release_document_operation(row["submission_id"], token)
                return content
        raise ValueError("Dokument nie jest dostępny do pobrania.")

    def _view_group(self, row, step, definition, signer="participant"):
        documents = step_documents(definition, step)
        state = document_step_state(row, step["id"])

        required_count = sum(
            bool(document.get("required", True))
            for document in documents
        )

        ready_count = sum(
            bool(document.get("required", True))
            and bool(
                document_item_state(
                    row,
                    step["id"],
                    document["id"],
                    primary_document_id=str(step.get("document_id") or ""),
                ).get("completed")
            )
            for document in documents
        )
        files = []
        generation_actions = []
        form_definition = None
        form_document_id = ""
        form_values = None
        waiting_for_collection_selection = False
        for document in documents:
            item = document_item_state(
                row,
                step["id"],
                document["id"],
                primary_document_id=str(step.get("document_id") or ""),
            )

            policy = group_document_policy(step, document)
            needs_data = (
                signer == "participant"
                and self.needs_data(document, item)
            )

            if needs_data and form_definition is None:
                operational_document = current_app.extensions[
                    "services"
                ].declaration_flow_service.operational_document(
                    document,
                    row,
                    self.repository,
                )

                form_definition = current_app.extensions[
                    "services"
                ].declaration_flow_service.document_fields_definition(
                    operational_document
                )

                form_document_id = document["id"]
                form_values = dict(row)
            if self._is_collection_document(document):
                collection_field = document.get("repeat_over") or "selected_trainings"
                selected_collection = parse_training_snapshots(row.get(collection_field))
                if (
                    not selected_collection
                    and not item.get("files")
                    and not item.get("generated_filename")
                    and not item.get("uploaded_filename")
                    and not item.get("office_filename")
                ):
                    waiting_for_collection_selection = True
                sources = item.get("files") or [
                    {"training_key": training["id"], "label": training["name"]}
                    for training in selected_collection
                ]
                for source in sources:
                    key = source.get("training_key") or ""
                    target = (item.get("instances") or {}).get(key) or {}
                    filename = (target.get("office_filename") or target.get("uploaded_filename") or
                                target.get("generated_filename") or "")
                    office_source = target.get("uploaded_filename") or (
                        target.get("generated_filename") if not policy["upload_required"] else "")
                    held = target.get("substate") == "signature_review"
                    can_upload = not held and (bool(policy["office_signature"] and office_source and not target.get("office_filename"))
                                  if signer == "office" else bool(policy["upload_required"] and
                                      (not policy["generate"] or target.get("generated_filename")) and
                                      not target.get("completed") and not target.get("uploaded_filename")))
                    files.append({"document_id": document["id"], "instance": key,
                                  "label": self._public_file_label(row, document, source),
                                  "description": document.get("description") or "",
                                  "filename": filename if policy["download"] or signer == "office" else "",
                                  "required": bool(document.get("required", True)),
                                  "signature_required": policy["participant_signature"],
                                  "office_signature_required": policy["office_signature"],
                                 "can_generate": bool(
                                    policy["generate"]
                                    and not needs_data
                                    and bool(parse_training_snapshots(
                                        row.get(document.get("repeat_over") or "selected_trainings")
                                    ))
                                    and not target.get("generated_filename")
                                    and not target.get("completed")
                                   ),
                                  "pending_generation": bool(
                                      policy["generate"] and not target.get("generated_filename")
                                      and not target.get("completed")
                                  ),
                                  "can_upload": can_upload,
                                  "verification_result": target.get("verification_result") or "",
                                "verification_message": (
                                    target.get("verification_message")
                                    or VERIFICATION_MESSAGES.get(
                                        target.get("verification_result"),
                                        "",
                                    )
                                ),
                                  "signed": bool(target.get("office_filename")),
                                  "completed": bool(target.get("completed")),
                                  "status": "Gotowy" if target.get("completed") else
                                      "Dokument sprawdza urząd" if held else
                                      "Oczekuje na podpis urzędu" if target.get("uploaded_filename") and policy["office_signature"] else
                                      "Oczekuje na podpis" if filename else "Brak dokumentu",
                                  "accept": ".pdf,application/pdf"})
                if signer == "participant" and any(
                    file["document_id"] == document["id"] and file["can_generate"]
                    for file in files
                ):
                    generation_actions.append({
                        "document_id": document["id"],
                        "label": participant_document_label(document),
                    })
                continue
            filename = (item.get("uploaded_filename") or item.get("generated_filename") or "") if signer == "office" else (
                item.get("office_filename") or item.get("uploaded_filename") or item.get("generated_filename") or "")
            office_source = item.get("uploaded_filename") or (
                item.get("generated_filename") if not policy["upload_required"] else "")
            held = item.get("substate") == "signature_review"
            can_upload = not held and (bool(policy["office_signature"] and office_source and not item.get("office_filename"))
                          if signer == "office" else bool(policy["upload_required"] and
                              (not policy["generate"] or item.get("generated_filename")) and
                              not item.get("completed") and not item.get("uploaded_filename")))
            if item.get("substate") == "failed" and not filename:
                continue
            files.append({"document_id": document["id"], "label": participant_document_label(document),
                          "description": document.get("description") or "", "filename": filename if policy["download"] or signer == "office" else "",
                          "required": bool(document.get("required", True)), "signature_required": policy["participant_signature"],
                          "office_signature_required": policy["office_signature"],
                          "can_generate": bool(
                                policy["generate"]
                                and not needs_data
                                and not item.get("generated_filename")
                                and not item.get("completed")
                            ),
                        "verification_result": item.get("verification_result") or "",
                        "verification_message": (
                            item.get("verification_message")
                            or VERIFICATION_MESSAGES.get(
                                item.get("verification_result"),
                                "",
                            )
                        ),
                          "signed": bool(item.get("office_filename")), "instance": "",
                          "completed": bool(item.get("completed")), "can_upload": can_upload,
                          "status": (
                                "Uzupełnij dane"
                                if needs_data
                                else "Gotowy"
                                if item.get("completed")
                                else "Dokument sprawdza urząd"
                                if held
                                else "Oczekuje na podpis urzędu"
                                if item.get("uploaded_filename") and policy["office_signature"]
                                else "Oczekuje na podpis"
                                if filename and policy["participant_signature"]
                                else "Brak dokumentu"
                            ),
                          "accept": ".pdf,application/pdf"})
        instruction = (step.get("user_instruction") or step.get("description") or
                       default_group_instruction(files, needs_data=form_definition is not None))
        can_generate = any(file["can_generate"] for file in files)
        aggregate_status = document_step_status(row, step)
        if signer == "participant" and any(
            file["can_generate"] and file["document_id"] in {"agreement", "training_agreement"}
            for file in files
        ):
            aggregate_status = {**aggregate_status,
                "title": "Umowa do wygenerowania",
                "message": "Wygeneruj brakujące umowy dla nowych szkoleń.",
                "next_action": "Wygeneruj brakujące umowy.",
                "substate": "ready"}
        aggregate_substate = (
            "collect_data"
            if form_definition is not None
            else aggregate_status["substate"]
        )
        if (
            aggregate_substate == "failed"
            and waiting_for_collection_selection
        ):
            aggregate_substate = "ready"
        return {"step_id": step["id"], "label": step.get("admin_label") or "Dokumenty", "group": True,
                "files": files, "generation_actions": generation_actions, "required_count": required_count, "ready_count": ready_count,
                "status": {"title": step.get("label") or "Dokumenty", "message": instruction},
                "instruction": (step.get("document_instructions") or {}).get(aggregate_substate) or {},
                "substate": aggregate_substate, "policy": {}, "can_generate": can_generate,
                "can_retry": can_generate or aggregate_substate in {"failed", "verification_error", "verification_failed"}, "form_definition": form_definition,
                "form_document_id": form_document_id, "values": form_values or dict(row),}

    def version_gap_files(self, submission, definition, document_id, training_key=""):
        item = self.documents._version_gap_entry(submission, definition, document_id, training_key)
        row = self.repository.get_by_id(self.documents._submission_id(submission))
        files = self.documents.submission_document_service.list_documents(row["submission_id"])
        return [file for file in files if file.get("document_id") == document_id
                and file.get("workflow_step_at_upload") == item["step_id"]
                and int(file.get("id") or 0) > int(item.get("minimum_file_id") or 0)
                and str(file.get("training_key") or "") == str(training_key or "")
                and file.get("status") not in {"superseded", "rejected", "rejected_no_capacity"}]

    def generate_version_gap(self, submission, definition, document_id):
        document = self.documents.get_document_by_id(definition, document_id)
        if not document or document.get("kind") != "generated_pdf":
            raise ValueError("Ten dokument nie jest generowany przez system.")
        existing = next((file for file in self.version_gap_files(submission, definition, document_id)
                         if file.get("status") == "generated"), None)
        if existing:
            return existing
        result = self.documents.generate_document(submission, definition, document_id, version_gap=True)
        self._refresh_version_gap(submission)
        return result

    def upload_version_gap(self, submission, definition, document_id, uploaded_file, training_key=""):
        if not uploaded_file or not uploaded_file.filename:
            raise ValueError("Wybierz plik dokumentu.")
        marker = self.documents._version_gap_entry(submission, definition, document_id, training_key)
        document = self.documents.get_document_by_id(definition, document_id)
        row = self.repository.get_by_id(self.documents._submission_id(submission))
        files = self.version_gap_files(row, definition, document_id, training_key)
        if any(file.get("status") in {"signed", "uploaded"} for file in files):
            raise ValueError("Dokument został już przyjęty.")
        if review_of(uploaded_file) is None and has_pending_review(
            self.documents.submission_document_service.list_documents(row["submission_id"]),
            document_id=document_id, training_key=training_key,
        ):
            raise ValueError(ALREADY_PENDING_MESSAGE)
        signature_required = bool(document.get("signature_required", True))
        if document.get("kind") == "generated_pdf" and not signature_required:
            raise ValueError("Ten dokument kończy się po wygenerowaniu.")
        data = uploaded_file.read()
        validate_pdf_upload(uploaded_file.filename, data, uploaded_file.mimetype)
        mime_type = "application/pdf"
        generated = next((file for file in files if file.get("status") == "generated"), None)
        if document.get("kind") == "generated_pdf" and not generated:
            raise ValueError("Najpierw wygeneruj dokument.")
        filename = build_uploaded_document_filename(
            row, document_id,
            self._uploaded_training_names(row, document_id, {"training_key": training_key} if training_key else None),
        )
        pdf_write = self.documents.document_storage_service.save_pdf_recoverable(storage=self.documents.storage,
            slug=row["form_slug"], filename=filename, document_bytes=data,
            document_type=self.documents._storage_document_type(document_id), signed=signature_required,
            unique=True)
        filename = pdf_write.filename
        storage_path = pdf_write.storage_path
        verification, outcome, verification_message = self._verify_upload_signature(
            row, data, filename, storage_path, signature_required, uploaded_file=uploaded_file,
            source_check=(lambda: self.documents.compare_signed_revision(
                row, generated["filename"], data, signed=False)) if generated else None,
        )
        accepted = outcome == "SIGNATURE_PRESENT"
        held = outcome == REVIEW_OUTCOME
        if held:
            verification["manual_review"] = pending_review("version_gap")
        if generated:
            revision_meta = generated.get("signature_validation_result") or {}
            verification.update({key: revision_meta[key] for key in
                ("form_version_id", "template_hash", "revision", "requires_signature")
                if key in revision_meta})
        verification["result_code"] = outcome
        recorded = self.documents.submission_document_service.record_document_metadata(
            submission_id=row["submission_id"], form_slug=row["form_slug"], filename=filename, file_bytes=data,
            document_id=document_id, document_type=self.documents.workflow_upload_metadata_type(document_id,
                signer="participant", signed=signature_required), original_filename=uploaded_file.filename,
            storage_path=storage_path, workflow_step_at_upload=marker["step_id"], mime_type=mime_type,
            training_key=training_key,
            signed=bool(signature_required and accepted),
            status="signed" if signature_required and accepted else "uploaded" if accepted else "rejected",
            signature_status=PENDING_SIGNATURE_STATUS if held else str(
                verification.get("validation_status") or "not_required").lower(),
            signature_validation_result=verification, uploaded_by_source="participant",
            dispatch_notification=review_of(uploaded_file) is None)
        if not recorded:
            try:
                self.documents.document_storage_service.rollback_pdf_write(
                    storage=self.documents.storage,
                    receipt=pdf_write,
                )
            except Exception:
                current_app.logger.exception(
                    "document_storage_rollback_failed submission_id=%s document_id=%s",
                    row["submission_id"],
                    document_id,
                )
            raise ValueError("Nie udało się zapisać metadanych dokumentu.")
        if accepted:
            self._refresh_version_gap(submission)
        return {
            "is_valid": accepted,
            "pending_review": held,
            "result": outcome,
            "message": verification_message,
        }

    def _refresh_version_gap(self, submission):
        from sqlalchemy import select
        from models import FormSubmission, SubmissionFile
        from services.form_version_service import FormVersionService
        with self.repository.session_factory() as db:
            model = db.execute(select(FormSubmission).where(FormSubmission.submission_id ==
                self.documents._submission_id(submission)).with_for_update()).scalar_one()
            FormVersionService().refresh_submission_completion(db, model)
            states = deepcopy(model.document_states or {})
            revisions = states.get("version_revisions") or {}
            for document_id, revision in revisions.items():
                if revision.get("status") != "completed" or not revision.get("requires_signature"):
                    continue
                signed_files = db.execute(select(SubmissionFile).where(
                    SubmissionFile.submission_id == model.id,
                    SubmissionFile.document_id == document_id,
                    SubmissionFile.signed.is_(True),
                    SubmissionFile.status == "signed",
                )).scalars().all()
                related = [file.id for file in signed_files if
                    (file.signature_validation_result or {}).get("form_version_id") == revision.get("version_id") and
                    (file.signature_validation_result or {}).get("template_hash") == revision.get("template_hash")]
                generated = db.execute(select(SubmissionFile).where(
                    SubmissionFile.id.in_(revision.get("file_ids") or [-1]),
                    SubmissionFile.submission_id == model.id,
                )).scalars().all()
                signed_keys = {file.training_key or "" for file in signed_files if file.id in related}
                if generated and all((file.training_key or "") in signed_keys for file in generated):
                    revision["signed_file_ids"] = related
                    revision["signature_status"] = "signed"
            model.document_states = states
            db.commit()

    def download_version_gap(self, submission, definition, document_id, filename):
        row = self.repository.get_by_id(self.documents._submission_id(submission))
        markers = ((row.get("data_json") or {}).get("_form_version_upgrade") or {}).get("missing_documents") or []
        file = next((file for marker in markers if marker.get("document_id") == document_id
                     for file in self.version_gap_files(row, definition, document_id,
                         str(marker.get("training_key") or ""))
                     if file.get("filename") == filename and file.get("status") == "generated"), None)
        if not file:
            raise ValueError("Dokument nie jest dostępny.")
        return self.documents.document_storage_service.read_document_bytes(
            storage=self.documents.storage, slug=row["form_slug"], filename=filename,
            metadata=file, submission_id=row["submission_id"], strict_metadata=True)

    def start(self, submission, definition, *, replaces_audit_operation_id=""):
        row, step, _ = self._current(
            submission,
            definition,
        )

        from services.observability import trace_declaration_generation

        if any(document.get("id") == "declaration" for document in step_documents(definition, step)):
            status = document_step_state(row, step["id"]).get("substate") or "pending"
            with trace_declaration_generation(row["submission_id"], step["id"], status):
                return self._start_group(
                    row, step, definition,
                    replaces_audit_operation_id=replaces_audit_operation_id,
                )
        return self._start_group(
            row, step, definition,
            replaces_audit_operation_id=replaces_audit_operation_id,
        )

    def _complete(self, row, step, state, token):
        if not state.get("completed"):
            state["completed"] = True
            self._save(row, step, state, token, "completed", "DOCUMENT_STEP_COMPLETED")

    def download(
        self,
        submission,
        definition,
        step_id,
        filename,
        *,
        signer="participant",
        document_id=None,
    ):
        # Dokumenty z zakończonych etapów pozostają dostępne dla uczestnika.
        row = self.repository.get_by_id(
            self.documents._submission_id(submission)
        )

        step = next(
            (
                item
                for item in definition.get("workflow", {}).get("steps", [])
                if item.get("id") == step_id
                and has_document_workflow(definition, item)
            ),
            None,
        )

        if not step:
            raise ValueError("Nie znaleziono dokumentu.")

        return self._download_group(
            row,
            step,
            definition,
            filename,
            signer,
            document_id,
        )
    def upload(
        self,
        submission,
        definition,
        step_id,
        uploaded_file,
        *,
        signer="participant",
        instance="",
        document_id="",
        actor=None,
    ):
        return self._upload_group(
            submission,
            definition,
            step_id,
            uploaded_file,
            document_id,
            signer,
            instance,
            actor,
        )

    def view(self, row, definition, *, signer="participant"):
        step = self.documents.composite_step(row, definition)

        if not step:
            return None

        return self._view_group(
            row,
            step,
            definition,
            signer,
        )

    def completed_files(self, row, definition):
        files = []

        for step in definition.get("workflow", {}).get("steps", []):
            documents = step_documents(definition, step)

            if not documents:
                continue

            state = document_step_state(row, step.get("id"))

            if not state.get("completed"):
                continue

            for document in documents:
                item = document_item_state(
                    row,
                    step["id"],
                    document["id"],
                    primary_document_id=str(step.get("document_id") or ""),
                )

                if self._is_collection_document(document):
                    for source in item.get("files") or []:
                        key = source.get("training_key") or ""

                        instance = (
                            (item.get("instances") or {}).get(key)
                            or {}
                        )

                        filename = (
                            instance.get("office_filename")
                            or instance.get("uploaded_filename")
                            or instance.get("generated_filename")
                        )

                        if (
                            filename
                            and group_document_policy(
                                step,
                                document,
                            )["download"]
                        ):
                            files.append({
                                "step_id": step["id"],
                                "document_id": document["id"],
                                "training_key": key,
                                "office_signed": bool(instance.get("office_filename")),
                                "label": self._public_file_label(
                                    row,
                                    document,
                                    source,
                                ),
                                "filename": filename,
                            })

                    continue

                filename = (
                    item.get("office_filename")
                    or item.get("uploaded_filename")
                    or item.get("generated_filename")
                )

                if (
                    filename
                    and group_document_policy(
                        step,
                        document,
                    )["download"]
                ):
                    files.append({
                        "step_id": step["id"],
                        "document_id": document["id"],
                                "training_key": "",
                                "office_signed": bool(item.get("office_filename")),
                        "label": participant_document_label(document),
                        "filename": filename,
                    })

        return files
