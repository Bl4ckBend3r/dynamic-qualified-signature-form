from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any, Callable, Mapping

from services.process_service import ProcessStatus
from services.status_catalog import build_status_view
from services.submission_document_service import SubmissionDocumentType
from services.public_submission_status_service import build_public_submission_status
from services.training_service import training_key
from services.submission_training_service import AGREEMENT_STAGE_LABELS, SubmissionTrainingService


logger = logging.getLogger(__name__)

class DocumentViewService:
    @staticmethod
    def participant_display_status(result: Mapping[str, Any], entries: list[dict]) -> Mapping[str, Any]:
        status = result.get("status") or {}
        agreements = [entry for entry in entries if entry["document_id"] == "agreement"]
        if not agreements:
            return status
        title = str(status.get("title") or result.get("status_title") or "")
        all_office_signed = all(entry["office_signed"] for entry in agreements)
        if "podpisana przez urząd" in title.lower() and not all_office_signed:
            return {"title": "Umowy w trakcie obsługi",
                    "message": "Aktualny status każdej umowy znajduje się na liście dokumentów.",
                    "variant": "neutral"}
        if "oczekuje na podpis urzędu" in title.lower() and all_office_signed:
            return {"title": "Umowy podpisane przez urząd",
                    "message": "Finalne umowy są dostępne do pobrania.", "variant": "success"}
        return status

    @staticmethod
    def build_participant_document_list(result: Mapping[str, Any], version_gaps: list[dict] | None = None,
                                        document_files: list[dict] | None = None) -> list[dict]:
        """One visible row per logical document and training instance.

        The views supplied by the existing flows remain the source of permissions,
        actions, and status. Older versions stay in metadata; this only selects
        the current presentation of each logical document.
        """
        selected: dict[tuple[str, str], tuple[tuple, dict]] = {}
        agreement_stages = result.get("agreement_stages") or {}
        agreement_stages_authoritative = bool(result.get("agreement_stages_authoritative"))
        sequence = 0

        def add(source: str, document_id: str, instance: str, item: Mapping[str, Any],
                *, label: str, kind: str, status: str, variant: str,
                filename: str = "", download_url: str = "", office_signed: bool = False) -> None:
            nonlocal sequence
            sequence += 1
            logical_id = "agreement" if document_id in {"agreement", "training_agreement"} else document_id
            key = (logical_id, str(instance or ""))
            # A newer required revision supersedes a completed earlier step.
            source_rank = {"completed": 0, "legacy": 1, "workflow": 2, "version_gap": 3}[source]
            rank = (source_rank, bool(office_signed), str(item.get("generated_at") or ""), sequence)
            entry = {"document_id": logical_id, "instance": key[1], "source": source,
                     "item": item, "label": label, "kind": kind, "status": status,
                     "variant": variant, "filename": filename, "download_url": download_url,
                     "office_signed": office_signed,
                     "can_download": bool(download_url or filename and (
                         source in {"completed", "version_gap"} or
                         source == "workflow" and (
                             not item.get("office_signature_required") or item.get("can_upload") or item.get("signed")
                         )
                     ))}
            previous = selected.get(key)
            if previous is None or rank > previous[0]:
                selected[key] = (rank, entry)

        for file in result.get("completed_document_files") or []:
            document_id = str(file.get("document_id") or "")
            stage = agreement_stages.get(str(file.get("training_key") or ""))
            if document_id in {"agreement", "training_agreement"} and (
                stage not in {None, "office_signed"}
            ):
                continue
            historical = (document_id in {"agreement", "training_agreement"}
                          and agreement_stages_authoritative and not stage)
            add("completed", document_id,
                str(file.get("training_key") or ""), file,
                label=str(file.get("label") or "Dokument"),
                kind="Umowa PDF" if document_id in {"agreement", "training_agreement"} else "Dokument PDF",
                status="Umowa historyczna" if historical else
                       "Umowa podpisana przez urząd" if file.get("office_signed") and document_id in {"agreement", "training_agreement"} else "Zakończony",
                variant="neutral" if historical else "success", filename=str(file.get("filename") or ""),
                office_signed=bool(file.get("office_signed")) and not historical)

        for agreement in result.get("agreement_items") or []:
            key = str(agreement.get("training_id") or agreement.get("id") or "")
            stage = agreement_stages.get(key) or agreement.get("agreement_stage")
            office_signed = bool(stage == "office_signed" and agreement.get("final_url")) if stage else bool(
                agreement.get("office_signed") and agreement.get("final_url"))
            uploaded = stage in {"awaiting_office", "office_signed"} if stage else bool(
                agreement.get("beneficiary_uploaded"))
            status = AGREEMENT_STAGE_LABELS[stage] if stage in AGREEMENT_STAGE_LABELS else (
                "Umowa podpisana przez urząd" if office_signed else
                "Oczekuje na podpis urzędu" if uploaded else
                "Oczekuje na podpis uczestnika" if agreement.get("filename") else
                "Oczekuje na wygenerowanie umowy")
            download_url = (agreement.get("final_url") if office_signed else
                            agreement.get("signed_url") if uploaded else agreement.get("url")) or ""
            add("legacy", "agreement", str(agreement.get("training_id") or agreement.get("id") or ""),
                agreement, label=f"Umowa — {agreement.get('training_name') or 'szkolenie'}",
                kind="Umowa PDF", status=status,
                variant="success" if office_signed else "warning" if uploaded or agreement.get("filename") or agreement.get("can_generate") else "neutral",
                filename=str((agreement.get("office_signed_filename") if office_signed else
                              agreement.get("signed_filename") if uploaded else agreement.get("filename")) or ""),
                download_url=str(download_url), office_signed=office_signed)

        if not result.get("document_step"):
            if (result.get("declaration_enabled") or result.get("can_fill_declaration")
                    or result.get("declaration_filename") or result.get("declaration_url")):
                completed = bool(result.get("declaration_completed") or result.get("declaration_signature_valid"))
                add("legacy", "declaration", "", result,
                    label=str(result.get("declaration_label") or "Deklaracja"), kind="Deklaracja PDF",
                    status="Podpisana" if completed else "Do podpisania" if result.get("declaration_url") else "Do przygotowania",
                    variant="success" if completed else "warning" if result.get("declaration_url") else "neutral",
                    filename=str(result.get("declaration_filename") or ""),
                    download_url=str(result.get("declaration_url") or ""))
            if not result.get("agreement_items") and result.get("agreement_required") and (
                not result.get("selection_snapshot_present") or result.get("has_selected_trainings")
            ) and (
                result.get("agreement_generated") or result.get("agreement_filename") or
                result.get("can_generate_agreement") or result.get("can_download_agreement") or
                result.get("can_upload_signed_agreement")
            ):
                add("legacy", "agreement", "", result, label="Umowa", kind="Umowa PDF",
                    status="Podpisana" if result.get("agreement_signature_valid") else
                           "Do podpisania" if result.get("agreement_url") else "Do przygotowania",
                    variant="success" if result.get("agreement_signature_valid") else "warning",
                    filename=str(result.get("agreement_filename") or ""),
                    download_url=str(result.get("agreement_url") or ""))

        step = result.get("document_step") or {}
        for file in step.get("files") or []:
            document_id = str(file.get("document_id") or step.get("document_id") or "")
            key = str(file.get("instance") or file.get("training_key") or "")
            stage = agreement_stages.get(key) if document_id in {"agreement", "training_agreement"} else None
            office_signed = stage == "office_signed" if stage else bool(file.get("signed"))
            add("workflow", document_id, str(file.get("instance") or file.get("training_key") or ""),
                file, label=str(file.get("label") or step.get("label") or "Dokument"),
                kind="Umowa PDF" if document_id in {"agreement", "training_agreement"} else "Dokument PDF",
                status=AGREEMENT_STAGE_LABELS[stage] if stage else
                       "Umowa podpisana przez urząd" if office_signed and document_id in {"agreement", "training_agreement"} else
                       str(file.get("status") or "W przygotowaniu"),
                variant="success" if office_signed or file.get("completed") and not stage else "warning" if stage or file.get("can_upload") or file.get("can_generate") else "neutral",
                filename=str(file.get("filename") or ""), office_signed=office_signed)

        for gap in version_gaps or []:
            add("version_gap", str(gap.get("document_id") or ""),
                str(gap.get("training_key") or ""), gap,
                label=str(gap.get("label") or "Dokument") +
                      (f" — {gap['training_name']}" if gap.get("training_name") else ""),
                kind="Umowa PDF" if gap.get("document_id") in {"agreement", "training_agreement"} else "Dokument PDF",
                status="Wymaga uzupełnienia", variant="warning",
                filename=str(gap.get("generated_filename") or ""))

        entries = [entry for _, entry in selected.values()]
        history_by_key: dict[tuple[str, str], list[dict]] = {}
        for file in sorted(document_files or [], key=lambda value: int(value.get("id") or 0), reverse=True):
            document_id = str(file.get("document_id") or "")
            if not document_id:
                continue
            logical_id = "agreement" if document_id in {"agreement", "training_agreement"} else document_id
            key = (logical_id, str(file.get("training_key") or ""))
            if key not in selected or not file.get("filename"):
                continue
            history_by_key.setdefault(key, []).append({"filename": file["filename"],
                                                        "status": file.get("status") or ""})
        for entry in entries:
            key = (entry["document_id"], entry["instance"])
            seen = {entry["filename"]}
            entry["history"] = []
            for old in history_by_key.get(key, []):
                if old["filename"] not in seen:
                    entry["history"].append(old)
                    seen.add(old["filename"])
            file = entry["item"]
            source = entry["source"]
            entry["needs_action"] = bool(
                source == "workflow" and (file.get("can_upload") or file.get("can_generate"))
                or source == "version_gap" and (
                    file.get("kind") == "uploaded_file"
                    or file.get("kind") == "generated_pdf" and (
                        not file.get("generated_filename") or file.get("signature_required")
                    )
                )
                or source == "legacy" and (
                    entry["document_id"] == "declaration" and (
                        result.get("can_fill_declaration") or result.get("can_upload_signed_declaration")
                    )
                    or entry["document_id"] == "agreement" and (
                        file.get("can_generate") or file.get("can_upload")
                        or file.get("can_download_for_action")
                        or not entry["instance"] and (
                            result.get("can_generate_agreement") or result.get("can_upload_signed_agreement")
                        )
                    )
                )
            )
        return sorted(entries, key=lambda entry: (entry["variant"] == "success", entry["label"].casefold()))

    def build_documents_view(
        self,
        *,
        row: Mapping[str, Any],
        documents_config: list[dict],
        download_url_builder: Callable[[str, bool], str],
        available_actions: list[dict] | None = None,
        document_files: list[Mapping[str, Any]] | None = None,
        allow_legacy_fallback: bool = True,
    ) -> dict:
        documents = []
        files_by_type = self._files_by_type(document_files or [])
        for document in documents_config:
            document_id = str(document.get("id") or "")
            metadata = self._metadata_for_document(files_by_type, document_id, signed=False)
            signed_metadata = self._metadata_for_document(files_by_type, document_id, signed=True)
            used_legacy_fallback = metadata is None
            filename = str((metadata or {}).get("filename") or "").strip()
            if not filename and allow_legacy_fallback:
                filename = self.document_filename(row, document_id)
                used_legacy_fallback = True
            signature_valid = self.document_signature_valid(row, document_id)
            if signed_metadata:
                signature_valid = bool(signed_metadata.get("signed")) and str(
                    signed_metadata.get("signature_status") or signed_metadata.get("status") or ""
                ).strip().lower() in {"tak", "valid", "signed"}
            if used_legacy_fallback and filename:
                logger.warning("Legacy document view fallback used for document_id=%s filename=%s.", document_id, filename)
            documents.append(
                {
                    "id": document.get("id"),
                    "label": document.get("label"),
                    "filename": filename,
                    "url": download_url_builder(filename, False) if filename else "",
                    "signature_required": document.get("signature_required", True),
                    "signature_valid": signature_valid,
                    "signature_status": (signed_metadata or metadata or {}).get("signature_status", ""),
                    "signature_validation_result": (signed_metadata or metadata or {}).get("signature_validation_result") or {},
                    "generated_at": (metadata or {}).get("generated_at"),
                    "signed_at": (signed_metadata or {}).get("signed_at"),
                    "agreement_number": (metadata or signed_metadata or {}).get("agreement_number", ""),
                    "training_key": (metadata or signed_metadata or {}).get("training_key", ""),
                    "source": "legacy" if used_legacy_fallback else "submission_file",
                    "used_legacy_fallback": used_legacy_fallback,
                    "can_download": bool(filename),
                    "can_upload": bool(filename) and not signature_valid,
                    "actions": [],
                }
            )

        status_view = build_status_view(str(row.get("process_status") or ""))
        return {
            "current_step": row.get("workflow_step") or "",
            "available_actions": available_actions or [],
            "documents": documents,
            **status_view,
        }

    @staticmethod
    def document_filename(row: Mapping[str, Any], document_id: str) -> str:
        if document_id == "declaration":
            return str(row.get("declaration_filename") or "").strip()
        if document_id in {"agreement", "training_agreement"}:
            return str(row.get("agreement_filename") or "").strip()
        return str(row.get(f"{document_id}_filename") or "").strip()

    @staticmethod
    def document_signature_valid(row: Mapping[str, Any], document_id: str) -> bool:
        if document_id == "declaration":
            return str(row.get("declaration_signature_valid") or "").strip().lower() == "tak"
        if document_id in {"agreement", "training_agreement"}:
            return str(row.get("agreement_signature_valid") or "").strip().lower() == "tak"
        return str(row.get(f"{document_id}_signature_valid") or "").strip().lower() == "tak"

    def _files_by_type(self, document_files: list[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
        grouped: dict[str, list[Mapping[str, Any]]] = {}
        for file_row in document_files:
            grouped.setdefault(str(file_row.get("document_type") or ""), []).append(file_row)
        return grouped

    def _metadata_for_document(
        self,
        files_by_type: dict[str, list[Mapping[str, Any]]],
        document_id: str,
        *,
        signed: bool,
    ) -> Mapping[str, Any] | None:
        document_type = self._document_type_for_view(document_id, signed=signed)
        rows = files_by_type.get(document_type) or []
        if not rows:
            legacy_type = SubmissionDocumentType.SIGNED_FORM_PDF if signed else SubmissionDocumentType.FORM_PDF
            rows = [row for row in files_by_type.get(legacy_type, []) if row.get("document_id") == document_id]
        return rows[-1] if rows else None

    def _document_type_for_view(self, document_id: str, *, signed: bool) -> str:
        if document_id == "declaration":
            return SubmissionDocumentType.SIGNED_DECLARATION if signed else SubmissionDocumentType.DECLARATION
        if document_id == "training_agreement":
            return (
                SubmissionDocumentType.SIGNED_TRAINING_AGREEMENT
                if signed
                else SubmissionDocumentType.TRAINING_AGREEMENT
            )
        if document_id == "agreement":
            return SubmissionDocumentType.SIGNED_AGREEMENT if signed else SubmissionDocumentType.AGREEMENT
        if document_id in {"", "form_submission"}:
            return SubmissionDocumentType.SIGNED_FORM_PDF if signed else SubmissionDocumentType.FORM_PDF
        return f"signed_{document_id}" if signed else document_id

    def build_additional_fields_result(
        self,
        *,
        submission_id: str,
        submission: dict,
        form_config: dict,
        additional_definition: dict,
        additional_action_url: str,
        status_labeler: Callable[[str, dict], str],
        additional_errors: dict | None = None,
        additional_values: dict | None = None,
    ) -> dict:
        row = submission["row"]
        raw_status = row.get("process_status") or ProcessStatus.ACCEPTED_WAITING_FOR_ADDITIONAL_FIELDS.value
        status_view = build_status_view(raw_status)
        status_row = {**row, "process_status": raw_status}
        public_status = build_public_submission_status(status_row, form_config=form_config)
        return {
            **public_status,
            "submission_id": submission_id,
            "form_slug": submission["form_slug"],
            "form_title": submission["form_title"],
            "message": public_status["status_description"],
            "process_status": public_status["effective_process_status"],
            "current_status": status_view["current_status"],
            "process_status_label": status_labeler(raw_status, form_config),
            "is_final": status_view["is_final"],
            "is_rejected": status_view["is_rejected"],
            "requires_user_action": status_view["requires_user_action"],
            "requires_officer_action": status_view["requires_officer_action"],
            "can_upload": False,
            "can_download": False,
            "visible_steps": ["additional_fields"],
            "visible_actions": ["save_additional_fields"],
            "needs_additional_fields": True,
            "additional_form_definition": additional_definition,
            "additional_action_url": additional_action_url,
            "additional_errors": additional_errors or {},
            "additional_values": additional_values or row,
            "declaration_filename": "",
            "declaration_url": None,
            "declaration_upload_url": None,
            "declaration_signature_valid": False,
            "agreement_generated": False,
            "training_agreements": [],
            "workflow": {"current_step": row.get("workflow_step") or "", "available_actions": [], "documents": []},
            "available_actions": [],
        }

    def build_documents_to_sign_result(
        self,
        *,
        submission_id: str,
        submission: dict,
        form_config: dict,
        declaration: dict,
        process_state,
        current_step: str,
        available_actions: list[dict],
        documents_view: dict,
        download_url_builder: Callable[[str, bool], str],
        office_download_url_builder: Callable[[str], str] | None = None,
        declaration_upload_url: str | None,
        generate_agreement_url: str,
        agreement_upload_url_builder: Callable[[str], str],
        agreement_upload_url: str,
        agreement_required: bool,
        agreement_template_configured: bool,
        status_labeler: Callable[[str, dict], str],
        available_filenames: set[str] | None = None,
    ) -> dict:
        row = submission["row"]
        status_view = build_status_view(process_state.status.value)
        public_status = build_public_submission_status(
            row,
            form_config=form_config,
            current_step=current_step,
        )
        training_agreements = _parse_json_list(row.get("training_agreements"))
        selected_trainings = _parse_json_list(row.get("selected_trainings"))
        has_selected_trainings = bool(selected_trainings)
        inactive_statuses = {
            "unselected", "cancelled", "cancelled_before_signed_agreement",
            "rejected", "inactive_without_signed_agreement", "removed",
        }
        selected_training_ids = {training_key(item) for item in selected_trainings if training_key(item)}
        selected_training_names = {
            training_key(item): str(item.get("name") or item.get("training_name") or "").strip()
            for item in selected_trainings if training_key(item)
        }
        raw_selection = row.get("selected_trainings")
        selection_snapshot_present = raw_selection is not None and str(raw_selection).strip() not in {"", "null", "None"}
        training_agreements = [
            agreement for agreement in training_agreements
            if str(agreement.get("participant_status") or "") not in inactive_statuses
            and (
                not selection_snapshot_present
                or training_key(agreement) in selected_training_ids
            )
        ]

        generated_training_ids = {
            training_key(item)
            for item in training_agreements
            if training_key(item) and str(item.get("filename") or "").strip()
        }
        pending_trainings = [
            item for item in selected_trainings
            if training_key(item) and training_key(item) not in generated_training_ids
        ]
        agreement_actions_allowed = bool(
            public_status["declaration_completed"]
            and str(process_state.status.value) not in {
                ProcessStatus.AUTO_REJECTED.value,
                ProcessStatus.OFFICER_REJECTED.value,
                ProcessStatus.PARTICIPANT_REJECTED.value,
                ProcessStatus.RETURNED_FOR_CORRECTION.value,
                ProcessStatus.AGREEMENT_REJECTED_BY_OFFICE.value,
                ProcessStatus.BENEFICIARY_AGREEMENT_REJECTED.value,
            }
        )
        if (
                (form_config.get("workflow") or {}).get("flow_mode") == "explicit"
                and not public_status.get("composite_document")
            ):
                agreement_actions_allowed = bool(
                    public_status["can_generate_agreement"]
                    or public_status["can_upload_signed_agreement"]
                )
        today_iso = date.today().isoformat()
        declaration_enabled = bool(declaration.get("enabled"))
        declaration_filename = declaration.get("filename", "")
        available = available_filenames

        def is_available(filename: str) -> bool:
            return bool(filename) and (available is None or filename in available)

        declaration_ready = bool(declaration_enabled and is_available(declaration_filename))

        training_agreement_views = []
        if agreement_template_configured:
            for agreement in training_agreements:
                status = str(agreement.get("participant_status") or "agreement_generated")
                office_signed = (status == "agreement_signed_by_office"
                                 and bool(agreement.get("office_signed_filename")))
                beneficiary_uploaded = bool(
                    agreement.get("signature_valid")
                    or agreement.get("is_locked")
                    or status in {
                        "agreement_uploaded_by_beneficiary",
                        "agreement_waiting_for_office_signature",
                        "agreement_signed_by_office",
                    }
                )
                downloaded = bool(
                    agreement.get("agreement_downloaded")
                    or status in {"agreement_downloaded", "agreement_waiting_for_beneficiary_signature"}
                )
                if office_signed:
                    description = "Finalna umowa jest dostępna do pobrania."
                elif beneficiary_uploaded:
                    description = "Szkolenie zostało zablokowane. Umowa oczekuje na podpis i potwierdzenie po stronie urzędu."
                elif downloaded:
                    description = "Podpisz pobraną umowę i wgraj podpisany plik."
                else:
                    description = "Pobierz umowę, podpisz ją i wgraj podpisany plik PDF."
                filename = str(agreement.get("filename") or "")
                signed_filename = str(agreement.get("signed_filename") or "")
                final_filename = str(agreement.get("office_signed_filename") or "")
                key = training_key(agreement)
                nested_training = agreement.get("training") if isinstance(agreement.get("training"), Mapping) else {}
                agreement_view = {
                    **agreement,
                    "training_id": key,
                    "training_name": str(agreement.get("training_name") or nested_training.get("name")
                                         or selected_training_names.get(key) or key),
                    "state": status,
                    "status_label": SubmissionTrainingService.agreement_stage_label(status),
                    "state_title": SubmissionTrainingService.agreement_stage_label(status),
                    "state_description": description,
                    "beneficiary_uploaded": beneficiary_uploaded,
                    "office_signed": office_signed,
                    "downloaded": downloaded,
                    "is_pending_generation": False,
                    "can_upload": bool(
                        agreement_actions_allowed
                        and
                        not beneficiary_uploaded
                        and filename
                        and status in {
                            "agreement_downloaded",
                            "agreement_waiting_for_beneficiary_signature",
                        }
                    ),
                    "can_download_for_action": bool(
                        agreement_actions_allowed and filename and not beneficiary_uploaded
                        and is_available(filename)
                    ),
                    "download_label": "Pobierz ponownie umowę PDF" if downloaded else "Pobierz umowę PDF",
                    "url": download_url_builder(filename, False) if is_available(filename) else "",
                    "signed_url": download_url_builder(signed_filename, True) if signed_filename else "",
                    "final_url": (office_download_url_builder(key) if office_download_url_builder else
                                  download_url_builder(final_filename, True)) if final_filename else "",
                    "upload_url": agreement_upload_url_builder(agreement.get("id", "")),
                }
                training_agreement_views.append(agreement_view)
            for training in pending_trainings:
                key = training_key(training)
                training_agreement_views.append({
                    "id": key,
                    "training_id": key,
                    "training_name": str(training.get("name") or key),
                    "number": "",
                    "filename": "",
                    "state": "selected",
                    "status_label": SubmissionTrainingService.agreement_stage_label("selected"),
                    "state_title": SubmissionTrainingService.agreement_stage_label("selected"),
                    "state_description": "Dla tego szkolenia nie wygenerowano jeszcze umowy.",
                    "participant_status_label": "Wybrane",
                    "beneficiary_uploaded": False,
                    "office_signed": False,
                    "downloaded": False,
                    "can_upload": False,
                    "can_generate": agreement_actions_allowed,
                    "is_pending_generation": True,
                    "is_locked": False,
                    "url": "",
                    "signed_url": "",
                    "final_url": "",
                    "upload_url": "",
                })

        return {
            **public_status,
            "has_selected_trainings": bool(selected_trainings),
            "selection_snapshot_present": selection_snapshot_present,
            "can_download_declaration": bool(public_status["can_download_declaration"] and declaration_ready),
            "can_upload_signed_declaration": bool(public_status["can_upload_signed_declaration"] and declaration_ready),
            "submission_id": submission_id,
            "form_slug": submission["form_slug"],
            "form_title": submission["form_title"],
            "message": public_status["status_description"],
            "status_title": public_status["status_title"],
            "process_status": public_status["effective_process_status"],
            "current_status": status_view["current_status"],
            "process_status_label": status_labeler(process_state.status.value, form_config),
            "is_final": status_view["is_final"],
            "is_rejected": status_view["is_rejected"],
            "requires_user_action": status_view["requires_user_action"],
            "requires_officer_action": status_view["requires_officer_action"],
            "can_upload": bool(
                public_status["can_upload_signed_declaration"]
                or public_status["can_upload_signed_agreement"]
            ),
            "can_download": bool(
                public_status["can_download_declaration"]
                or public_status["can_download_agreement"]
            ),
            "visible_steps": [
                step
                for step, visible in {
                    "declaration": declaration_enabled,
                    "agreement": agreement_template_configured
                    and (bool(pending_trainings) or bool(training_agreements)),
                }.items()
                if visible
            ],
            "visible_actions": [action.get("id") for action in available_actions if action.get("id")],
            "workflow": {
                "current_step": current_step,
                "available_actions": available_actions,
                "documents": documents_view["documents"],
            },
            "available_actions": available_actions,
            "declaration_filename": declaration_filename,
            "declaration_url": (
                download_url_builder(declaration_filename, False)
                if declaration_ready and public_status["can_download_declaration"]
                else None
            ),
            "declaration_upload_url": declaration_upload_url if declaration_ready and public_status["can_upload_signed_declaration"] else None,
            "declaration_signature_valid": str(row.get("declaration_signature_valid", "")).strip().lower() == "tak",
            "agreement_blocked": public_status["agreement_blocked"],
            "agreement_block_reason": public_status["blocking_reason"],
            "can_generate_agreement": bool(
                agreement_template_configured
                and agreement_actions_allowed
                and pending_trainings
            ),
            "generate_agreement_url": generate_agreement_url,
            "agreement_required": agreement_required,
            "agreement_template_configured": agreement_template_configured,
            "agreement_configuration_error": (
                "Brak szablonu umowy dla tego formularza."
                if agreement_required and not agreement_template_configured
                else ""
            ),
            "agreement_generated": agreement_template_configured
            and str(row.get("agreement_generated", "")).strip().lower() == "tak",
            "agreement_filename": row.get("agreement_filename", ""),
            "agreement_generated_at": row.get("agreement_generated_at", ""),
            "agreement_generated_at_iso": row.get("agreement_generated_at", "") or today_iso,
            "agreement_signature_valid": str(row.get("agreement_signature_valid", "")).strip().lower() == "tak",
            "agreement_signature_error": row.get("agreement_signature_error", ""),
            "agreement_url": (
                download_url_builder(str(row.get("agreement_filename") or ""), False)
                if (
                    agreement_template_configured
                    and public_status["can_download_agreement"]
                    and is_available(str(row.get("agreement_filename") or ""))
                )
                else ""
            ),
            "agreement_upload_url": (
                agreement_upload_url
                if agreement_template_configured and public_status["can_upload_signed_agreement"]
                else None
            ),
            "training_agreements": training_agreement_views,
            "agreement_items": training_agreement_views,
            "uploadable_training_agreements": [item for item in training_agreement_views if item["can_upload"]],
            "all_required_agreements_uploaded": bool(training_agreement_views) and all(
                not item["is_pending_generation"] and item["beneficiary_uploaded"]
                for item in training_agreement_views
            ),
        }


def _parse_json_list(value: str | list | None) -> list[dict]:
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
