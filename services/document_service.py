from __future__ import annotations

import re
import json
from hashlib import sha256
from collections import Counter
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Mapping
from flask import Flask, current_app, has_app_context, request, url_for

from form_loader import build_consents_view, build_submission_view
from services.access_token_service import AccessTokenService
from services.agreement_context_service import (
    build_training_agreement_value_context,
    upgrade_training_agreement_total_placeholder,
)
from services.documents.agreement_template_context_service import build_agreement_render_context
from services.documents.agreement_docx_template_service import parse_stored_agreement_docx
from services.documents.declaration_template_context_service import build_declaration_render_context
from services import document_naming_service as naming
from services.documents.document_storage_service import DocumentStorageService
from services.documents.document_view_service import DocumentViewService
from services.documents.pdf_render_service import (
    PdfRenderService,
    generate_document_pdf_bytes as render_document_pdf_bytes,
)
from services.documents.signed_document_service import SignedDocumentService
from services.documents.pdf_revision_service import compare_pdf_revision, compare_hashed_signed_prefix
from services.file_metadata import resolve_pdf_storage_path
from services.process_service import ProcessStatus
from services.signature_review_service import (
    ALREADY_PENDING_MESSAGE,
    PENDING_MESSAGE,
    PENDING_SIGNATURE_STATUS,
    REVIEW_OUTCOME,
    finish_verification,
    has_pending_review,
    pending_review,
    review_of,
)
from services.submission_document_service import SubmissionDocumentService, SubmissionDocumentType
from services.training_service import format_price_pln, parse_decimal_price, parse_training_snapshots, training_key
from services.upload_validation import UploadValidationError, validate_pdf_upload
from services.workflow_service import workflow_document_action, workflow_step_document_id


FILENAME_SAFE_PATTERN = re.compile(r"[^A-Za-z0-9ąćęłńóśźżĄĆĘŁŃÓŚŹŻ_-]+")
BODY_OPEN_PATTERN = re.compile(r"<body\b[^>]*>", re.IGNORECASE)


def append_filename_sequence(filename: str, sequence: int) -> str:
    path = Path(filename)
    stem = path.stem
    if stem.casefold().endswith("-umowa"):
        stem = f"{stem[:-6]}-{sequence}-umowa"
    else:
        stem = f"{stem}-{sequence}"
    return f"{stem}{path.suffix or '.pdf'}"


def build_unique_collection_filenames(filenames: list[str]) -> list[str]:
    """Disambiguate duplicate PDF names without collapsing collection items."""
    normalized = [Path(filename).name for filename in filenames]
    counts = Counter(filename.casefold() for filename in normalized)
    used: set[str] = set()
    result: list[str] = []
    for sequence, filename in enumerate(normalized, start=1):
        candidate = filename
        if counts[filename.casefold()] > 1:
            candidate = append_filename_sequence(filename, sequence)
        collision = 2
        base_candidate = candidate
        while candidate.casefold() in used:
            path = Path(base_candidate)
            candidate = f"{path.stem}-{collision}{path.suffix or '.pdf'}"
            collision += 1
        used.add(candidate.casefold())
        result.append(candidate)
    return result


def build_available_storage_filename(
    *,
    storage_service: DocumentStorageService,
    storage,
    slug: str,
    filename: str,
    document_type: str | None,
    signed: bool = False,
) -> str:
    """Return a filename which does not overwrite an existing storage object."""
    base_filename = Path(filename).name
    if not hasattr(storage_service, "document_exists"):
        return base_filename
    candidate = base_filename
    sequence = 2
    while True:
        storage_path = resolve_pdf_storage_path(
            storage,
            slug,
            candidate,
            document_type=document_type,
            signed=signed,
        )
        if not storage_service.document_exists(
            storage=storage,
            slug=slug,
            filename=candidate,
            metadata={"storage_path": storage_path},
        ):
            return candidate
        candidate = append_filename_sequence(base_filename, sequence)
        sequence += 1


def build_unique_collection_numbers(numbers: list[str]) -> list[str]:
    """Ensure every agreement instance has a distinct public number."""
    normalized = [str(number or "").strip() for number in numbers]
    counts = Counter(number.casefold() for number in normalized)
    return [
        f"{number}/{sequence}" if counts[number.casefold()] > 1 else number
        for sequence, number in enumerate(normalized, start=1)
    ]


class DocumentType:
    DECLARATION = "declaration"
    AGREEMENT = "agreement"
    TRAINING_AGREEMENT = "training_agreement"


DEFAULT_DOCUMENT_CONFIG = {
    "enabled": False,
    "template": "",
    "filename_pattern": "",
    "signature_required": True,
}


class DocumentService:
    def __init__(
        self,
        storage=None,
        submission_repository=None,
        audit_log_service=None,
        access_token_service: AccessTokenService | None = None,
        pdf_render_service: PdfRenderService | None = None,
        document_storage_service: DocumentStorageService | None = None,
        signed_document_service: SignedDocumentService | None = None,
        document_view_service: DocumentViewService | None = None,
        submission_document_service: SubmissionDocumentService | None = None,
        strict_document_metadata_read: bool = False,
    ) -> None:
        self.storage = storage
        self.submission_repository = submission_repository
        self.audit_log_service = audit_log_service
        self.access_token_service = access_token_service or AccessTokenService()
        self.pdf_render_service = pdf_render_service or PdfRenderService()
        self.document_storage_service = document_storage_service or DocumentStorageService()
        self.signed_document_service = signed_document_service or SignedDocumentService()
        self.document_view_service = document_view_service or DocumentViewService()
        self.submission_document_service = submission_document_service or SubmissionDocumentService(
            submission_repository=submission_repository,
            storage=storage,
        )
        self.strict_document_metadata_read = strict_document_metadata_read
        from services.documents.document_workflow_service import DocumentWorkflowService
        from contextvars import ContextVar
        self._document_operation_token = ContextVar("document_operation_token", default=None)
        self.document_workflow = DocumentWorkflowService(self)

    def get_documents_config(self, form_config: dict) -> list[dict]:
        from services.form_config_service import FormConfigService

        return FormConfigService().normalize_documents_config(form_config)

    def _require_version_completion(self, submission: dict) -> None:
        session_factory = getattr(self.submission_repository, "session_factory", None)
        if not session_factory:
            return
        from sqlalchemy import select
        from models import FormSubmission
        from services.form_version_service import FormVersionService

        with session_factory() as db:
            record = db.execute(select(FormSubmission).where(
                FormSubmission.submission_id == self._submission_id(submission)
            )).scalar_one()
            from services.submission_decision_service import ConditionalApproval
            if ConditionalApproval.active(record):
                from services.form_version_service import FormVersionError
                raise FormVersionError("Przed przygotowaniem dokumentów uzupełnij i rozlicz warunkową decyzję.")
            if (record.data_json or {}).get("_form_version_upgrade"):
                FormVersionService().require_submission_data_complete(db, record)

    def generate_document(
        self,
        submission: dict,
        form_config: dict,
        document_id: str,
        context_extra: dict | None = None,
        force: bool = False,
        version_gap: bool = False,
        revision_metadata: dict | None = None,
        revision_step_id: str = "",
    ) -> dict:
        if document_id != DocumentType.DECLARATION:
            return self._generate_document_impl(submission, form_config, document_id, context_extra, force, version_gap,
                                                revision_metadata, revision_step_id)
        from services.observability import trace_declaration_generation

        row = self._row(submission)
        status = (
            "signed" if str(row.get("declaration_signed") or "").lower() == "tak"
            else "generated" if str(row.get("declaration_generated") or "").lower() == "tak"
            else "pending"
        )
        with trace_declaration_generation(
            str(row.get("submission_id") or ""),
            str(row.get("workflow_step") or row.get("workflow_stage") or ""),
            status,
        ):
            return self._generate_document_impl(submission, form_config, document_id, context_extra, force, version_gap,
                                                revision_metadata, revision_step_id)

    def _generate_document_impl(
        self,
        submission: dict,
        form_config: dict,
        document_id: str,
        context_extra: dict | None = None,
        force: bool = False,
        version_gap: bool = False,
        revision_metadata: dict | None = None,
        revision_step_id: str = "",
    ) -> dict:
        from services.observability import declaration_trace

        diagnostic = declaration_trace() if document_id == DocumentType.DECLARATION else None
        gap = self._version_gap_entry(submission, form_config, document_id) if version_gap else None
        from services.submission_decision_service import ConditionalApproval
        if not revision_metadata and (not version_gap or ConditionalApproval.active(self._row(submission))):
            self._require_version_completion(submission)
            self.require_workflow_document_action(submission, document_id, "generate_document", form_config)
        document = self.get_document_by_id(form_config, document_id)
        if not document:
            raise ValueError(f"Unknown document_id: {document_id}")
        if document_id == DocumentType.DECLARATION:
            from services.documents.declaration_flow_service import DeclarationFlowService
            document = {**document, "fields": DeclarationFlowService.submission_document_fields(document, form_config)}
        if not document.get("enabled", True):
            updates = self._not_required_updates(document_id, form_config)
            self._update_submission(submission, updates)
            return {"enabled": False, "filename": "", "created": False, "document_id": document_id}

        row = self._row(submission)
        slug = self._slug(submission)
        submission_id = self._submission_id(submission)
        composite = {"id": revision_step_id} if revision_step_id else {"id": gap["step_id"]} if gap else self.composite_step(row, form_config)
        resolved_context_extra = dict(context_extra or {})
        agreement_number = ""
        if document_id == DocumentType.AGREEMENT:
            generated_date = str(resolved_context_extra.get("generated_date") or date.today().isoformat())
            agreement_number = self.build_document_number(
                document,
                submission_id=submission_id,
                sequence=1,
                generated_date=generated_date,
            )
            if revision_metadata:
                agreement_number = f"{agreement_number}/R{revision_metadata['revision']}"
            resolved_context_extra.update(
                {
                    "generated_date": generated_date,
                    "agreement_generated_at": generated_date,
                    "agreement_sequence": 1,
                    "agreement_number": agreement_number,
                }
            )
        existing_filename = str(row.get(f"{document_id}_filename") or "").strip()
        generated_field = f"{document_id}_generated"

        if document_id == DocumentType.DECLARATION:
            existing_filename = str(row.get("declaration_filename") or "").strip()
            generated_field = "declaration_generated"
        if document_id == DocumentType.AGREEMENT:
            existing_filename = str(row.get("agreement_filename") or "").strip()
            generated_field = "agreement_generated"

        if not revision_metadata and not composite and not force and row.get(generated_field, "").strip().lower() == "tak" and existing_filename:
            try:
                self.storage.get_pdf_bytes(slug, existing_filename)
            except Exception:
                if diagnostic:
                    current_app.logger.warning("declaration_existing_pdf_unavailable", extra={
                        "event": "declaration_existing_pdf_unavailable",
                        "stage": "storage_read", "reason_code": "DOCUMENT_FILE_READ_FAILED",
                    })
                else:
                    current_app.logger.warning("Brak PDF %s w storage, regeneruję.", existing_filename)
            else:
                return {
                    "enabled": True,
                    "filename": existing_filename,
                    "created": False,
                    "document_id": document_id,
                }

        document_values = {field["name"]: row["data_json"][field["name"]]
            for field in document.get("fields") or [] if field.get("name") in (row.get("data_json") or {})}
        render_row = {**row, **document_values, **resolved_context_extra}
        filename = self.build_filename_for_document(document, render_row, document_id)
        if revision_metadata:
            filename = (f"{Path(filename).stem}-v{revision_metadata['form_version_id']}"
                        f"-r{revision_metadata['revision']}.pdf")
        if composite:
            filename = f"{Path(filename).stem}-{submission_id}-{composite['id']}.pdf"
            if document_id not in {DocumentType.DECLARATION, DocumentType.AGREEMENT, DocumentType.TRAINING_AGREEMENT}:
                filename = f"{Path(filename).stem}-v{row.get('form_version_id') or 'legacy'}.pdf"
            from services.documents.document_workflow_service import document_item_state
            revision = document_item_state(row, composite["id"], document_id,
                primary_document_id=str(composite.get("document_id") or "")).get("data_sha256", "")
            if revision:
                filename = f"{Path(filename).stem}-{revision[:16]}.pdf"
            existing_names = {file.get("filename") for file in
                self.submission_document_service.list_documents(submission_id)}
            base_filename = filename
            sequence = 2
            while filename in existing_names:
                filename = append_filename_sequence(base_filename, sequence)
                sequence += 1
        else:
            filename = build_available_storage_filename(
                storage_service=self.document_storage_service,
                storage=self.storage,
                slug=slug,
                filename=filename,
                document_type=self._storage_document_type(document_id),
                signed=False,
            )
        # The render view combines fields; the persisted form definition stays unchanged.
        render_fields = ([*(form_config.get("fields") or []),
            *({**field, "document_usage": {**(field.get("document_usage") or {}), document_id: True}}
              for field in document.get("fields") or [])]
            if document_id != DocumentType.DECLARATION else list(document.get("fields") or []))
        render_definition = {**form_config, "fields": render_fields}
        if diagnostic:
            diagnostic.stage = "context_build"
        context = build_document_pdf_context(
            form_definition=render_definition,
            submission_id=submission_id,
            row=render_row,
            submission_view=build_submission_view(render_definition, render_row),
            consents_view=build_consents_view(render_definition, render_row),
            pdf_image_url=self.resolve_pdf_image_url(form_config),
            document_type=document_id,
        )
        context.update(resolved_context_extra)
        self._add_collection_context(context, render_row)
        if document_id == DocumentType.DECLARATION:
            context = build_declaration_render_context(
                context,
                form_definition=render_definition,
                fields=render_definition["fields"],
            )
            from services.training_service import parse_training_snapshots
            for field in document.get("fields") or []:
                if field.get("type") == "training_selection":
                    selected = parse_training_snapshots(render_row.get(field["name"]))
                    context["selected_trainings"] = context["selected_trainings_normalized"] = selected
        if diagnostic:
            diagnostic.stage = "template_load"
        template_html = self.resolve_document_template(document)
        if diagnostic:
            diagnostic.stage = "pdf_conversion"
        document_bytes = self.pdf_render_service.render_document_pdf_bytes(
            app=current_app._get_current_object(),
            template_name="declaration_template.html",
            template_html=template_html,
            context=context,
        )
        if diagnostic:
            diagnostic.stage = "storage_write"
        with self.document_storage_service.transactional_pdf_write(
            storage=self.storage,
            slug=slug,
            filename=filename,
            document_bytes=document_bytes,
            document_type=self._storage_document_type(document_id),
            signed=False,
        ) as storage_path:
            if diagnostic:
                diagnostic.stage = "metadata_write"
            recorded = self.submission_document_service.record_generated_document(
                submission_id=submission_id,
                form_slug=slug,
                filename=filename,
                file_bytes=document_bytes,
                document_id=document_id,
                document_type=self._document_metadata_type(document_id, signed=False),
                agreement_number=agreement_number,
                workflow_step_at_upload=composite["id"] if composite else "",
                storage_path=storage_path,
                storage=self.storage,
                revision_metadata=revision_metadata,
            )
            self._require_metadata_record(recorded, filename)
            if diagnostic:
                diagnostic.stage = "storage_write"
        self._log_document_write(
            submission,
            filename=filename,
            document_type=self._document_metadata_type(document_id, signed=False),
            storage_path=storage_path,
            metadata_recorded=recorded,
        )
        updates = self._generated_updates(document_id, filename)
        if document_id == DocumentType.AGREEMENT:
            updates["agreement_generated_at"] = resolved_context_extra["generated_date"]
        if updates and not revision_metadata:
            if diagnostic:
                diagnostic.stage = "workflow_update"
            self._update_submission(submission, updates)
        if diagnostic:
            diagnostic.document_status = "generated"
        self._audit("DOCUMENT_GENERATED", submission, metadata={"document_id": document_id, "filename": filename,
            **({"revision": revision_metadata["revision"], "form_version_id": revision_metadata["form_version_id"]}
               if revision_metadata else {})})
        return {
            "enabled": True,
            "document_id": document_id,
            "kind": document.get("kind"),
            "filename": filename,
            "generated": True,
            "created": True,
            "document": document,
        }

    def _version_gap_entry(self, submission, form_config, document_id, training_key=""):
        from services.documents.document_workflow_service import has_document_workflow, step_documents
        row = self._row(submission)
        marker = ((row.get("data_json") or {}).get("_form_version_upgrade") or {}).get("missing_documents") or []
        item = next((item for item in marker if item.get("document_id") == document_id
                     and str(item.get("training_key") or "") == str(training_key or "")), None)
        if not item:
            raise ValueError("Dokument nie jest wymagany do uzupełnienia.")
        step = next((step for step in (form_config.get("workflow") or {}).get("steps") or []
                     if step.get("id") == item.get("step_id") and has_document_workflow(form_config, step)), None)
        configured = any(document.get("id") == document_id and document.get("required", True)
                         for document in step_documents(form_config, step)) if step else False
        if not configured and not (item.get("revision_version_id") and self.get_document_by_id(form_config, document_id)):
            raise ValueError("Dokument nie należy do aktualnej wersji formularza.")
        return item

    def generate_documents_for_collection(
        self,
        submission: dict,
        form_config: dict,
        document_id: str,
        collection_field: str,
        item_alias: str,
        context_extra: dict | None = None,
        revision_metadata: dict | None = None,
        revision_step_id: str = "",
    ) -> list[dict]:
        if not revision_metadata:
            self._require_version_completion(submission)
            self.require_workflow_document_action(submission, document_id, "generate_document", form_config)
        document = self.get_document_by_id(form_config, document_id)
        if not document:
            raise ValueError(f"Unknown document_id: {document_id}")
        row = self._row(submission)
        slug = self._slug(submission)
        submission_id = self._submission_id(submission)
        items = parse_training_snapshots(row.get(collection_field)) or normalize_selected_items(row.get(collection_field))
        composite = {"id": revision_step_id} if revision_step_id else self.composite_step(row, form_config)
        collection_files = self.submission_document_service.list_documents(submission_id)
        used_filenames = {str(file.get("filename") or "") for file in collection_files}
        used_numbers = {str(file.get("agreement_number") or "") for file in collection_files
                        if file.get("agreement_number")}
        existing_files = {str(f.get("training_key")): f for f in collection_files
            if composite and f.get("workflow_step_at_upload") == composite["id"] and f.get("document_id") == document_id
            and not f.get("signed") and f.get("status") not in {"superseded", "rejected", "rejected_no_capacity"}
            and (not revision_metadata or (f.get("signature_validation_result") or {}).get("form_version_id") ==
                 revision_metadata["form_version_id"])}
        previous_agreements = normalize_selected_items(row.get("training_agreements"))
        previous_by_id = {str(item.get("id")): item for item in previous_agreements}
        if not composite:
            # Records may carry their own id ("agreement-x"); a signed one wins over a draft.
            previous_by_id.update({training_key(item): item for item in sorted(
                previous_agreements, key=lambda item: bool(item.get("signed_filename")))})
        if not items:
            raise RuntimeError("Nie wybrano elementów do wygenerowania dokumentów.")

        generated_date = (context_extra or {}).get("generated_date") or date.today().isoformat()
        template_html = self.resolve_document_template(document)
        if document_id in {DocumentType.AGREEMENT, DocumentType.TRAINING_AGREEMENT}:
            template_html = upgrade_training_agreement_total_placeholder(
                template_html,
                show_all_trainings_total=bool(document.get("show_all_trainings_total", True)),
            )
        generated_documents = []
        prepared_documents = []
        for sequence, item in enumerate(items, start=1):
            agreement_value_context = build_training_agreement_value_context(items, item)
            item_id = item.get("id") or item.get("value") or f"{item_alias}_{sequence}"
            agreement_number = self.build_document_number(
                document,
                submission_id=submission_id,
                sequence=sequence,
                generated_date=generated_date,
            )
            if revision_metadata:
                agreement_number = f"{agreement_number}/R{revision_metadata['revision']}"
            render_row = {
                **row,
                **(context_extra or {}),
                item_alias: item,
                "training": item,
                "training_id": item_id,
                "training_name": item.get("name", item.get("label", "")),
                "training_price": item.get("price", ""),
                "training_price_formatted": item.get("price_formatted") or format_price_pln(item.get("price"), item.get("currency")),
                "agreement_sequence": sequence,
                "agreement_number": agreement_number,
                "generated_date": generated_date,
                "agreement_generated_at": generated_date,
                collection_field: [item],
                "selected_trainings": [item],
                "selected_trainings_normalized": [item],
                **agreement_value_context,
            }
            record = {
                "id": str(item_id),
                "training_id": str(item_id),
                "training_name": item.get("name", item.get("label", "")),
                "training_price": item.get("price", ""),
                "training_price_formatted": item.get("price_formatted") or format_price_pln(item.get("price"), item.get("currency")),
                "sequence": sequence,
                "number": agreement_number,
                "agreement_number": agreement_number,
                "generated_at": generated_date,
                "filename": "",
                "signed": False,
                "signature_valid": False,
                "signed_filename": "",
                "signature_type": "",
                "signature_error": "",
            }
            render_row.update(
                {
                    "training_agreement": record,
                    "agreement": record,
                    "training_agreements": [record],
                }
            )
            prepared_documents.append(
                {
                    "item_id": item_id,
                    "render_row": render_row,
                    "record": record,
                    "filename": self.build_filename_for_document(document, render_row, document_id),
                }
            )

        unique_filenames = build_unique_collection_filenames(
            [prepared["filename"] for prepared in prepared_documents]
        )
        unique_numbers = build_unique_collection_numbers(
            [prepared["record"]["agreement_number"] for prepared in prepared_documents]
        )
        for prepared, filename, agreement_number in zip(
            prepared_documents,
            unique_filenames,
            unique_numbers,
            strict=True,
        ):
            item_id = prepared["item_id"]
            render_row = prepared["render_row"]
            record = prepared["record"]
            previous = previous_by_id.get(str(item_id), {})
            if not revision_metadata and str(previous.get("filename") or "").strip():
                generated_documents.append(dict(previous))
                continue
            if composite and str(item_id) in existing_files:
                existing = existing_files[str(item_id)]
                record.update(previous)
                record.update(filename=existing["filename"], agreement_number=existing.get("agreement_number") or agreement_number)
                generated_documents.append(record)
                continue
            original_number = agreement_number
            revision = 2
            while agreement_number in used_numbers:
                agreement_number = f"{original_number}/R{revision}"
                revision += 1
            used_numbers.add(agreement_number)
            if composite:
                filename = f"{Path(filename).stem}-{submission_id}-{composite['id']}.pdf"
                original_name = Path(filename)
                revision = 2
                while filename in used_filenames:
                    filename = f"{original_name.stem}-v{revision}{original_name.suffix}"
                    revision += 1
                used_filenames.add(filename)
            if revision_metadata:
                filename = (f"{Path(filename).stem}-v{revision_metadata['form_version_id']}"
                            f"-r{revision_metadata['revision']}.pdf")
            if not composite:
                filename = build_available_storage_filename(
                    storage_service=self.document_storage_service,
                    storage=self.storage,
                    slug=slug,
                    filename=filename,
                    document_type=self._storage_document_type(document_id),
                    signed=False,
                )
            record["filename"] = filename
            record["number"] = agreement_number
            record["agreement_number"] = agreement_number
            render_row["agreement_number"] = agreement_number
            render_row["agreement_filename"] = filename
            context = build_document_pdf_context(
                form_definition=form_config,
                submission_id=submission_id,
                row=render_row,
                submission_view=build_submission_view(form_config, render_row),
                consents_view=build_consents_view(form_config, render_row),
                pdf_image_url=self.resolve_pdf_image_url(form_config),
                document_type=document_id,
            )
            context.update(render_row)
            self._add_collection_context(context, render_row)
            context = build_agreement_render_context(
                context,
                form_definition=form_config,
                training=render_row.get("training") or item,
                all_trainings=render_row.get("all_selected_trainings") or [item],
            )
            document_bytes = self.pdf_render_service.render_document_pdf_bytes(
                app=current_app._get_current_object(),
                template_name="declaration_template.html",
                template_html=template_html,
                context=context,
            )
            with self.document_storage_service.transactional_pdf_write(
                storage=self.storage,
                slug=slug,
                filename=filename,
                document_bytes=document_bytes,
                document_type=self._storage_document_type(document_id),
                signed=False,
            ) as storage_path:
                recorded = self.submission_document_service.record_generated_document(
                    submission_id=submission_id,
                    form_slug=slug,
                    filename=filename,
                    file_bytes=document_bytes,
                    document_id=document_id,
                    document_type=self._document_metadata_type(document_id, signed=False),
                    agreement_number=record["agreement_number"],
                    training_key=str(item_id),
                    workflow_step_at_upload=(composite or {}).get("id", ""),
                    storage_path=storage_path,
                    storage=self.storage,
                    revision_metadata=revision_metadata,
                )
                self._require_metadata_record(recorded, filename)
            self._log_document_write(
                submission,
                filename=filename,
                document_type=self._document_metadata_type(document_id, signed=False),
                storage_path=storage_path,
                metadata_recorded=recorded,
            )
            generated_documents.append(record)

        updates = {
            "agreement_generated": "Tak",
            "agreement_filename": generated_documents[0]["filename"] if generated_documents else "",
            "agreement_generated_at": generated_date,
            "training_agreements": serialize_json_list([
                *[item for item in previous_agreements if str(item.get("id")) not in {str(record["id"]) for record in generated_documents}],
                *generated_documents,
            ]),
            "process_status": ProcessStatus.AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE.value,
        }
        if not revision_metadata:
            self._update_submission(submission, updates)
        self._audit(
            "DOCUMENT_GENERATED",
            submission,
            metadata={"document_id": document_id, "count": len(generated_documents),
                **({"revision": revision_metadata["revision"], "form_version_id": revision_metadata["form_version_id"]}
                   if revision_metadata else {})},
        )
        return generated_documents

    def upload_signed_document(
        self,
        submission: dict,
        document_id: str,
        uploaded_file,
        instance_id: str | None = None,
    ) -> dict:
        if not uploaded_file or not uploaded_file.filename:
            raise ValueError("Nie wybrano podpisanego pliku PDF.")
        self._require_version_completion(submission)
        self.require_workflow_document_action(submission, document_id, "await_signature")
        row = self._row(submission)
        previous_status = str(row.get("process_status") or "")
        slug = self._slug(submission)
        uploaded_bytes = uploaded_file.read()
        self.signed_document_service.validate_pdf_bytes(uploaded_bytes)
        try:
            validate_pdf_upload(uploaded_file.filename, uploaded_bytes, getattr(uploaded_file, "mimetype", None))
        except UploadValidationError as exc:
            raise ValueError(str(exc)) from exc
        source_filename, signed_filename, update_target = self._signed_document_target(row, document_id, instance_id)
        if review_of(uploaded_file) is None and has_pending_review(
            self.submission_document_service.list_documents(self._submission_id(submission)),
            document_id=document_id, training_key=str(instance_id or ""),
        ):
            raise ValueError(ALREADY_PENDING_MESSAGE)

        verification = current_app.extensions["services"].document_signing_service.verify_uploaded_pdf(
            uploaded_bytes,
            current_app.config["TEMP_DIR"],
        )
        is_signed = bool(verification.get("is_signed"))
        verification["source_revision_match"] = None
        verification["document_validation_status"] = "SKIPPED"
        verification["document_reason_code"] = "NOT_REQUIRED"
        outcome = finish_verification(
            verification, uploaded_file=uploaded_file,
            source_check=(lambda: self.compare_signed_revision(row, source_filename, uploaded_bytes, signed=False))
            if source_filename and current_app.config.get("DOCUMENT_SOURCE_MATCH_REQUIRED", True) else None,
        )
        is_valid = outcome == "SIGNATURE_PRESENT"
        if outcome == REVIEW_OUTCOME:
            return self._hold_signed_document(
                submission, document_id, uploaded_file, uploaded_bytes, verification, str(instance_id or ""),
            )
        current_app.logger.info(
            "signed_document_verification document_id=%s result=%s reason_code=%s source_revision_match=%s",
            document_id, verification.get("result"), verification.get("reason_code"),
            verification.get("source_revision_match"),
            extra={
                "event": "signed_document_verification",
                "document_id": document_id,
                "result": verification.get("result"),
                "reason_code": verification.get("reason_code"),
                "source_revision_match": verification.get("source_revision_match"),
            },
        )
        coordinated_training_upload = bool(
            is_valid
            and document_id == DocumentType.TRAINING_AGREEMENT
            and current_app.config.get("DATABASE_URL")
        )
        if is_valid:
            signed_filename = naming.build_uploaded_document_filename(
                row, document_id,
                self.document_workflow._uploaded_training_names(
                    row, document_id,
                    {"training_key": instance_id} if instance_id else None,
                ),
            )
            pdf_write = self.document_storage_service.save_pdf_recoverable(
                storage=self.storage,
                slug=slug,
                filename=signed_filename,
                document_bytes=uploaded_bytes,
                document_type=self._storage_document_type(document_id),
                signed=True,
                unique=True,
            )
            signed_filename = pdf_write.filename
            storage_path = pdf_write.storage_path
            try:
                recorded = self.submission_document_service.record_signed_document(
                    submission_id=self._submission_id(submission),
                    form_slug=slug,
                    filename=signed_filename,
                    file_bytes=uploaded_bytes,
                    document_id=document_id,
                    document_type=self._document_metadata_type(document_id, signed=True),
                    original_filename=str(uploaded_file.filename or ""),
                    signature_status=str(verification.get("validation_status") or "present").lower(),
                    signature_validation_result=verification,
                    training_key=str(instance_id or ""),
                    storage_path=storage_path,
                    storage=self.storage,
                    uploaded_by_source="participant",
                    dispatch_notification=not coordinated_training_upload and review_of(uploaded_file) is None,
                )
                self._require_metadata_record(recorded, signed_filename)
            except Exception:
                self.document_storage_service.rollback_pdf_write(storage=self.storage, receipt=pdf_write)
                raise
            self._log_document_write(
                submission,
                filename=signed_filename,
                document_type=self._document_metadata_type(document_id, signed=True),
                storage_path=storage_path,
                metadata_recorded=recorded,
            )

        updates = self._signed_updates(
            row,
            document_id,
            signed_filename,
            verification,
            is_signed,
            is_valid,
            update_target,
        )
        if is_valid and document_id == DocumentType.DECLARATION:
            updates["data_json"] = self.signed_declaration_snapshot(row, uploaded_bytes, signed_filename)
        if coordinated_training_upload:
            # The normalized training row owns this status. It is committed with
            # the required-audit marker by the route's finalization transaction.
            updates.pop("process_status", None)
        else:
            self._update_submission(submission, updates)
        new_status = str(updates.get("process_status") or previous_status)
        if is_valid and not coordinated_training_upload and new_status != previous_status:
            self._record_document_workflow_event(
                submission,
                previous_status=previous_status,
                new_status=new_status,
                document_id=document_id,
            )
        if not coordinated_training_upload:
            self._audit("SIGNED_DOCUMENT_UPLOADED", submission, metadata={"document_id": document_id})
            self._audit("SIGNATURE_VERIFIED" if is_valid else "SIGNATURE_INVALID", submission, metadata=verification)
        return {
            "source_filename": source_filename,
            "signed_filename": signed_filename if is_valid else "",
            "verification": verification,
            "is_signed": is_signed,
            "is_valid": is_valid,
            "updates": updates,
            "checksum_sha256": sha256(uploaded_bytes).hexdigest() if is_valid else "",
            "requires_audit_finalize": coordinated_training_upload,
        }

    def _hold_signed_document(self, submission, document_id, uploaded_file, content, verification, instance_id) -> dict:
        """Store a file that differs from the document handed out; nothing in the submission changes until an officer decides."""
        if not current_app.extensions["services"].document_signing_service.can_hold:
            raise ValueError(f"{verification.get('reason') or 'Dokument wymaga sprawdzenia.'} Skontaktuj się z urzędem.")
        row = self._row(submission)
        verification["manual_review"] = pending_review("document")
        verification["result_code"] = REVIEW_OUTCOME
        receipt = self.document_storage_service.save_pdf_recoverable(
            storage=self.storage, slug=self._slug(submission),
            filename=naming.build_uploaded_document_filename(
                row, document_id,
                self.document_workflow._uploaded_training_names(
                    row, document_id, {"training_key": instance_id} if instance_id else None),
            ),
            document_bytes=content, document_type=self._storage_document_type(document_id), signed=True, unique=True,
        )
        try:
            recorded = self.submission_document_service.record_document_metadata(
                submission_id=self._submission_id(submission), form_slug=self._slug(submission),
                filename=receipt.filename, file_bytes=content, document_id=document_id,
                document_type=self._document_metadata_type(document_id, signed=True),
                original_filename=str(uploaded_file.filename or ""), signed=False, status="rejected",
                signature_status=PENDING_SIGNATURE_STATUS, signature_validation_result=verification,
                training_key=instance_id, storage_path=receipt.storage_path, storage=self.storage,
                uploaded_by_source="participant",
            )
            self._require_metadata_record(recorded, receipt.filename)
        except Exception:
            self.document_storage_service.rollback_pdf_write(storage=self.storage, receipt=receipt)
            raise
        self._audit("SIGNATURE_REVIEW_REQUIRED", submission, metadata={
            "document_id": document_id, "reason_code": verification.get("reason_code")})
        return {
            "source_filename": "", "signed_filename": "", "verification": verification, "is_signed": True,
            "is_valid": False, "pending_review": True, "message": PENDING_MESSAGE, "updates": {},
            "checksum_sha256": "", "requires_audit_finalize": False,
        }

    def build_download_url(
        self,
        submission: dict,
        filename: str,
        signed: bool = False,
        *,
        access_token: str | None = None,
    ) -> str:
        values = {"slug": self._slug(submission), "filename": filename}
        token = str(access_token or "").strip() or self.ensure_access_token(submission)
        if token:
            values["token"] = token
        endpoint = "documents.download_signed_pdf" if signed else "documents.download_pdf"
        return url_for(endpoint, **values)

    def ensure_access_token(self, submission: dict) -> str:
        row = self._row(submission)
        token = str(row.get("access_token") or "").strip()
        if token:
            return token
        if self.access_token_service.hashed_storage or self.access_token_service.row_storage:
            # SEC-021: issue a hashed link token; never write plaintext to the row.
            return self.access_token_service.link_token(row) if row.get("submission_id") else ""
        token = self.access_token_service.generate_token()
        row["access_token"] = token
        if self.submission_repository and row.get("submission_id"):
            self.submission_repository.update(row["submission_id"], {"access_token": token})
        return token

    def verify_download_token(self, submission: dict, token: str | None) -> bool:
        # SEC-021: verify against stored digests (expiry, revocation); never mint here.
        return self.access_token_service.verify_required_token(self._row(submission), token)

    def read_document_bytes_for_download(self, submission: dict, filename: str, *, signed: bool) -> bytes:
        clean_filename = Path(filename).name
        metadata = self._file_metadata(submission, clean_filename, signed=signed)
        any_metadata = (self.submission_repository.get_file_metadata(
            self._submission_id(submission), clean_filename, signed=None)
            if metadata is None and self.submission_repository else None)
        selected = metadata or any_metadata
        if selected and str(selected.get("status") or "").lower() in {"rejected", "rejected_no_capacity", "superseded"}:
            raise FileNotFoundError(clean_filename)
        return self.document_storage_service.read_document_bytes(
            storage=self.storage,
            slug=self._slug(submission),
            filename=clean_filename,
            metadata=metadata,
            submission_id=self._submission_id(submission),
            strict_metadata=self.strict_document_metadata_read,
        )

    def compare_signed_revision(self, submission: dict, filename: str, uploaded: bytes, *, signed: bool):
        """Bind a signed upload to the exact stored source file and its checksum."""
        if not filename:
            return False, "ERROR", "DOCUMENT_SOURCE_MISSING", ""
        try:
            source = self.read_document_bytes_for_download(submission, filename, signed=signed)
            metadata = self._file_metadata(submission, Path(filename).name, signed=signed)
        except Exception:
            return False, "ERROR", "DOCUMENT_READ_ERROR", ""
        expected_hash = (metadata or {}).get("checksum_sha256")
        if expected_hash and sha256(source).hexdigest() != expected_hash:
            return False, "ERROR", "DOCUMENT_SOURCE_HASH_MISMATCH", ""
        matches, reason_code, method = compare_pdf_revision(source, uploaded)
        status = "VALID" if matches else "ERROR" if reason_code == "DOCUMENT_IDENTITY_UNCONFIRMED" else "INVALID"
        return matches, status, reason_code, method

    def compare_office_signed_revision(
        self, row: dict, filename: str, uploaded: bytes, *, document_id: str,
        step_id: str, training_key: str, source_file_id: int | None = None,
        minimum_file_id: int = 0, allow_metadata_repair: bool = False, actor: dict | None = None,
    ):
        """Compare with the exact accepted participant file for this workflow instance."""
        expected_type = self.workflow_upload_metadata_type(
            document_id, signer="participant", signed=True)
        candidates = [file for file in self.submission_document_service.list_documents(row["submission_id"])
            if file.get("submission_id") == row.get("id")
            and file.get("public_submission_id") == row.get("submission_id")
            and file.get("form_slug") == row.get("form_slug")
            and file.get("filename") == filename
            and file.get("document_id") == document_id
            and file.get("document_type") == expected_type
            and file.get("workflow_step_at_upload") == step_id
            and str(file.get("training_key") or "") == str(training_key or "")
            and file.get("uploaded_by_source") == "participant"
            and file.get("status") == "signed" and file.get("signed") is True
            and int(file.get("id") or 0) > minimum_file_id
            and (source_file_id is None or file.get("id") == source_file_id)
            and (file.get("signature_validation_result") or {}).get("result_code") in {"VALID_SIGNATURE", "SIGNATURE_PRESENT"}]
        if len(candidates) != 1:
            return False, "ERROR", "DOCUMENT_SOURCE_METADATA_MISSING", ""
        metadata = candidates[0]
        checksum = str(metadata.get("checksum_sha256") or "")
        size = metadata.get("size_bytes")
        if (not metadata.get("storage_path") or not isinstance(size, int) or isinstance(size, bool)
                or size <= 0 or not re.fullmatch(r"[0-9a-fA-F]{64}", checksum)):
            return False, "ERROR", "DOCUMENT_SOURCE_METADATA_MISSING", ""
        try:
            source = self.document_storage_service.read_document_bytes(
                storage=self.storage, slug=row["form_slug"], filename=filename,
                metadata=metadata, submission_id=row["submission_id"], strict_metadata=True)
        except Exception:
            matches, reason, method = compare_hashed_signed_prefix(uploaded, size, checksum)
            status = "VALID" if matches else "ERROR" if reason == "DOCUMENT_IDENTITY_UNCONFIRMED" else "INVALID"
            return matches, status, reason, method
        source_hash = sha256(source).hexdigest()
        if len(source) != size or source_hash != checksum.lower():
            # The accepted checksum can still identify the exact original prefix
            # when the bytes currently stored at storage_path have changed.
            matches, _, method = compare_hashed_signed_prefix(uploaded, size, checksum)
            if matches:
                return True, "VALID", "OK", method
            proof = metadata.get("signature_validation_result") or {}
            if (allow_metadata_repair and actor and actor.get("id")
                    and proof.get("upload_sha256") == source_hash
                    and proof.get("storage_sha256") == source_hash):
                matches, _, method = compare_hashed_signed_prefix(uploaded, len(source), source_hash)
                if matches and self._repair_office_source_metadata(
                    row, metadata, source, source_hash, actor=actor):
                    return True, "VALID", "OK", "repaired_" + method
            return False, "ERROR", "DOCUMENT_SOURCE_HASH_MISMATCH", ""
        matches, reason, method = compare_pdf_revision(source, uploaded)
        status = "VALID" if matches else "ERROR" if reason == "DOCUMENT_IDENTITY_UNCONFIRMED" else "INVALID"
        return matches, status, reason, method

    def _repair_office_source_metadata(self, row, metadata, source: bytes, digest: str, *, actor: dict) -> bool:
        """Repair only a row whose independent admission hashes confirm stored bytes."""
        from sqlalchemy import select
        from models import FormSubmission, SubmissionFile
        from services.audit_log_service import pending_audit_state

        repository = self.submission_repository
        if not getattr(repository, "session_factory", None):
            return False
        audit = current_app.extensions["services"].audit_log_service
        with repository.session_factory() as db:
            submission = db.execute(select(FormSubmission).where(
                FormSubmission.id == metadata["submission_id"],
                FormSubmission.submission_id == row["submission_id"],
                FormSubmission.form_slug == row["form_slug"],
            ).with_for_update()).scalar_one_or_none()
            file = db.execute(select(SubmissionFile).where(
                SubmissionFile.id == metadata["id"],
                SubmissionFile.submission_id == metadata["submission_id"],
            ).with_for_update()).scalar_one_or_none()
            if (submission is None or file is None or pending_audit_state(submission)
                    or file.storage_path != metadata["storage_path"]
                    or file.checksum_sha256 != metadata["checksum_sha256"]
                    or file.size_bytes != metadata["size_bytes"]
                    or file.filename != metadata["filename"]
                    or file.document_id != metadata["document_id"]
                    or file.document_type != metadata["document_type"]
                    or file.workflow_step_at_upload != metadata["workflow_step_at_upload"]
                    or file.training_key != metadata["training_key"]
                    or file.status != "signed" or not file.signed
                    or file.uploaded_by_source != "participant"):
                return False
            proof = file.signature_validation_result or {}
            if (proof.get("result_code") not in {"VALID_SIGNATURE", "SIGNATURE_PRESENT"}
                    or proof.get("upload_sha256") != digest
                    or proof.get("storage_sha256") != digest
                    or self.storage.read_bytes(file.storage_path) != source):
                return False
            old_hash, old_size = file.checksum_sha256, file.size_bytes
            file.checksum_sha256 = digest
            file.size_bytes = len(source)
            marker = audit.stage_pending(
                submission, event_type="OFFICE_SOURCE_METADATA_REPAIRED",
                submission_id=submission.submission_id, form_slug=submission.form_slug,
                old_value={"checksum_sha256": old_hash, "size_bytes": old_size},
                new_value={"checksum_sha256": digest, "size_bytes": len(source)},
                actor=str(actor.get("email") or "admin"),
                metadata={"source_file_id": file.id, "method": "independent_admission_hashes"},
                required_permission="can_make_decision",
                continuation={"kind": "office_source_metadata_repair"},
                operation_key=f"office-source-repair:{file.id}:{digest}",
            )
            db.commit()
            audit.write_pending(marker)
            audit.clear_pending(submission, marker["operation_id"])
            db.commit()
        return True

    def recover_office_source_metadata_audit(self, submission_id: str) -> None:
        """Finish a previously committed repair before another manual upload."""
        from sqlalchemy import select
        from models import FormSubmission
        from services.audit_log_service import pending_audit_state

        repository = self.submission_repository
        if not getattr(repository, "session_factory", None):
            return
        audit = current_app.extensions["services"].audit_log_service
        with repository.session_factory() as db:
            submission = db.execute(select(FormSubmission).where(
                FormSubmission.submission_id == submission_id).with_for_update()).scalar_one_or_none()
            marker = pending_audit_state(submission) if submission else {}
            if (marker.get("required_permission") != "can_make_decision"
                    or (marker.get("continuation") or {}).get("kind") != "office_source_metadata_repair"):
                return
            audit.write_pending(marker)
            audit.clear_pending(submission, marker["operation_id"])
            db.commit()

    def build_documents_view(self, submission: dict, form_config: dict, available_actions: list[dict] | None = None,
                             *, access_token: str | None = None) -> dict:
        row = self._row(submission)
        document_files = self.available_document_files(submission)
        view = self.document_view_service.build_documents_view(
            row=row,
            documents_config=self.get_documents_config(form_config),
            download_url_builder=lambda filename, signed=False: self.build_download_url(
                submission, filename, signed=signed, access_token=access_token),
            available_actions=available_actions,
            document_files=document_files,
            allow_legacy_fallback=not getattr(self.submission_repository, "supports_file_metadata", False),
        )
        view["available_filenames"] = {
            str(item.get("filename") or "") for item in document_files if item.get("filename")
        }
        return view

    def available_document_files(self, submission: dict) -> list[dict]:
        self.submission_document_service.backfill_existing_legacy_documents(submission)
        if getattr(self.submission_repository, "supports_file_metadata", False):
            return self.submission_document_service.list_available_documents(submission)

        available = []
        for candidate in self.submission_document_service.sync_from_legacy_fields(submission):
            if self.document_storage_service.document_exists(
                storage=self.storage,
                slug=self._slug(submission),
                filename=str(candidate.get("filename") or ""),
                metadata=None,
            ):
                available.append({**candidate, "storage_exists": True})
        return available

    def _file_metadata(self, submission: dict, filename: str, *, signed: bool) -> dict | None:
        submission_id = self._submission_id(submission)
        inferred_type = self._infer_document_type_for_filename(self._row(submission), filename, signed=signed)
        if inferred_type:
            metadata = self.submission_document_service.get_document_file(
                submission_id,
                document_type=inferred_type,
                filename=filename,
            )
            if metadata:
                return metadata
        if not self.submission_repository or not hasattr(self.submission_repository, "get_file_metadata"):
            return None
        return self.submission_repository.get_file_metadata(submission_id, filename, signed=signed)

    def _infer_document_type_for_filename(self, row: Mapping[str, Any], filename: str, *, signed: bool) -> str:
        clean_filename = Path(filename).name
        if clean_filename == str(row.get("pdf_filename") or ""):
            return self._document_metadata_type("form_submission", signed=False)
        if clean_filename == str(row.get("signed_pdf_filename") or ""):
            return self._document_metadata_type("form_submission", signed=True)
        if clean_filename == str(row.get("declaration_filename") or ""):
            return self._document_metadata_type(DocumentType.DECLARATION, signed=False)
        if clean_filename == str(row.get("declaration_signed_filename") or ""):
            return self._document_metadata_type(DocumentType.DECLARATION, signed=True)
        if clean_filename == str(row.get("agreement_filename") or ""):
            return self._document_metadata_type(DocumentType.AGREEMENT, signed=False)
        if clean_filename == str(row.get("agreement_signed_filename") or ""):
            return self._document_metadata_type(DocumentType.AGREEMENT, signed=True)
        for agreement in parse_json_list(row.get("training_agreements")):
            if clean_filename == str(agreement.get("filename") or ""):
                return self._document_metadata_type(DocumentType.TRAINING_AGREEMENT, signed=False)
            if clean_filename == str(agreement.get("signed_filename") or ""):
                return self._document_metadata_type(DocumentType.TRAINING_AGREEMENT, signed=True)
        return ""

    def build_filename(self, pattern: str, submission: dict) -> str:
        fallback = f"{naming.sanitize_filename_part(submission.get('submission_id'), 'dokument')}.pdf"
        return naming.build_filename_from_pattern(pattern, submission, fallback)

    def build_filename_for_document(self, document: Mapping[str, Any], row: Mapping[str, Any], document_id: str) -> str:
        if document_id == DocumentType.DECLARATION:
            return naming.build_declaration_filename(row, document)
        if document_id in {DocumentType.AGREEMENT, DocumentType.TRAINING_AGREEMENT}:
            fallback = naming.build_agreement_filename(row, document)
            return naming.build_filename_from_pattern(normalize_text(document.get("filename_pattern")), row, fallback)
        return self.build_filename(normalize_text(document.get("filename_pattern")), dict(row))

    def get_document_by_id(self, form_config: dict, document_id: str) -> dict | None:
        for document in self.get_documents_config(form_config):
            if document.get("id") == document_id:
                return document
        return None

    def resolve_template_html(self, template_path: str) -> str | None:
        normalized_path = str(template_path or "").replace("\\", "/").strip().strip("/")
        if not normalized_path:
            return None
        if any(part in {"", ".", ".."} for part in normalized_path.split("/")):
            raise RuntimeError("Nieprawidłowa ścieżka szablonu dokumentu.")
        forms_dir = current_app.config["NEXTCLOUD_FORMS_DIR"].strip("/")
        output_dir = current_app.config["NEXTCLOUD_OUTPUT_DIR"].strip("/")
        if not normalized_path.startswith((f"{forms_dir}/", f"{output_dir}/")):
            normalized_path = f"{forms_dir}/{normalized_path}"
        template_html = self.storage.read_text_or_empty(normalized_path)
        if not template_html.strip():
            raise RuntimeError(f"Nie znaleziono szablonu dokumentu w Nextcloud: {normalized_path}")
        return template_html

    def resolve_document_template(self, document: Mapping[str, Any]) -> str:
        if document.get("template_source") == "builder":
            from services.documents.document_builder_service import render_document_builder_template

            return render_document_builder_template(
                document.get("builder_document") or {},
                "declaration" if document.get("id") == "declaration" else
                "agreement" if document.get("id") in {"agreement", "training_agreement"} else "document",
            )
        if document.get("template_source") == "docx":
            try:
                return parse_stored_agreement_docx(self.storage, document.get("template_metadata") or {}).html
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc
        inline_template = str(document.get("template_html") or "").strip()
        if inline_template:
            return inline_template
        template_path = str(document.get("template") or "").strip()
        if template_path:
            resolved = self.resolve_template_html(template_path)
            if resolved:
                return resolved
        document_id = str(document.get("id") or "")
        if document_id in {DocumentType.AGREEMENT, DocumentType.TRAINING_AGREEMENT}:
            raise RuntimeError("Brak szablonu umowy dla tego formularza.")
        raise RuntimeError("Brak szablonu dokumentu dla tego formularza.")

    def resolve_pdf_image_url(self, form_definition: dict) -> str | None:
        image_value = form_definition.get("logo_url") or form_definition.get("header_image")
        if not image_value:
            return None
        normalized = str(image_value).replace("\\", "/").lstrip("/")
        if normalized.startswith(("http://", "https://")):
            return normalized
        if normalized.startswith("static/"):
            normalized = normalized[len("static/"):]
        if normalized.startswith("assets/"):
            return request.url_root.rstrip("/") + "/" + normalized
        return request.url_root.rstrip("/") + "/static/" + normalized

    def build_document_number(
        self,
        document: Mapping[str, Any],
        *,
        submission_id: str,
        sequence: int,
        generated_date: str,
    ) -> str:
        from services.documents.document_generation_service import build_document_number

        return build_document_number(
            document,
            submission_id=submission_id,
            sequence=sequence,
            generated_date=generated_date,
        )

    def _row(self, submission: dict) -> dict:
        return submission.get("row") if isinstance(submission.get("row"), dict) else submission

    def _slug(self, submission: dict) -> str:
        return str(submission.get("form_slug") or self._row(submission).get("form_slug") or "").strip()

    def _submission_id(self, submission: dict) -> str:
        return str(submission.get("submission_id") or self._row(submission).get("submission_id") or "").strip()

    def require_workflow_document_action(self, submission, document_id, action, form_config=None):
        workflow = getattr(self, "workflow_service", None)
        if not workflow:
            return
        row = self._row(submission)
        definition = form_config or workflow.definition_for(row)
        if definition.get("workflow", {}).get("flow_mode") != "explicit":
            return
        step = workflow._find_step(definition, workflow.get_current_step(row, definition)) or {}
        from services.documents.document_workflow_service import has_document_workflow, document_states
        if has_document_workflow(definition, step):
            # Composite uploads must pass the lifecycle's verification and completion gate.
            from services.documents.document_workflow_service import step_documents
            allowed_ids = {item["id"] for item in step_documents(definition, step)}
            if document_id in allowed_ids and action == "generate_document" and self._document_operation_token.get() and document_states(row).get("document_operation") == self._document_operation_token.get():
                return
            raise ValueError("Użyj czynności złożonego etapu dokumentowego.")
        if workflow_document_action(step, document_id) != action:
            raise ValueError("Ta czynność dokumentowa nie jest dostępna na bieżącym etapie workflow.")

    def _update_submission(
        self,
        submission: dict,
        updates: dict,
        *,
        advance_workflow: bool = True,
    ) -> bool:
        row = self._row(submission)
        workflow = getattr(self, "workflow_service", None)
        definition = workflow.definition_for(row) if workflow else {}
        explicit = definition.get("workflow", {}).get("flow_mode") == "explicit"
        if explicit:
            # Metadata is owned here; workflow status is owned by the graph.
            updates.pop("process_status", None)
        row.update(updates)
        submission_id = self._submission_id(submission)
        if self.submission_repository and submission_id:
            saved = self.submission_repository.update(submission_id, updates)
            if (saved and advance_workflow and explicit and submission_id not in workflow._driving
                    and not self.composite_step(row, definition)):
                step = workflow._find_step(definition, workflow.get_current_step(row, definition)) or {}
                document_id = workflow_step_document_id(step)
                action = workflow_document_action(step, document_id)
                prefix = "agreement" if document_id in {"agreement", "training_agreement"} else "declaration" if document_id == "declaration" else ""
                generated = prefix and (updates.get(f"{prefix}_filename") or updates.get("training_agreements"))
                signed = prefix and str(updates.get(f"{prefix}_signature_valid") or "").lower() in {"tak", "true"}
                if document_id == "training_agreement" and updates.get("training_agreements"):
                    agreements = normalize_selected_items(updates["training_agreements"])
                    signed = bool(agreements) and all(item.get("signature_valid") is True for item in agreements)
                if (action == "generate_document" and generated) or (action == "await_signature" and signed):
                    workflow.advance_after_action(row, definition)
            return saved
        return False

    def resume_training_agreement_upload(self, submission_id: str, continuation: Mapping[str, Any]) -> None:
        """Run idempotent effects that must wait for both required audit events."""
        row = self.submission_repository.get_by_id(submission_id) or {}
        if not row:
            raise RuntimeError("Nie znaleziono zgłoszenia dla kontynuacji uploadu umowy.")
        if continuation.get("dispatch_document_notification", True):
            current_app.extensions["services"].mail_dispatch_service.dispatch_document_received_notification(
                submission_id,
                document_id=str(continuation.get("document_id") or DocumentType.TRAINING_AGREEMENT),
                filename=str(continuation.get("filename") or ""),
                checksum_sha256=str(continuation.get("checksum_sha256") or ""),
            )
        workflow = getattr(self, "workflow_service", None)
        definition = workflow.definition_for(row) if workflow else {}
        if not workflow or (definition.get("workflow") or {}).get("flow_mode") != "explicit":
            return
        if submission_id in workflow._driving:
            return
        replaces_audit_operation_id = str(continuation.get("_audit_operation_id") or "")
        if self.composite_step(row, definition):
            if (
                continuation.get("kind") in {
                    "composite_training_agreement_signed_upload",
                    "composite_office_agreement_signed_upload",
                }
                and continuation.get("completed")
            ):
                workflow.advance_after_action(
                    row, definition,
                    replaces_audit_operation_id=replaces_audit_operation_id,
                )
            return
        step = workflow._find_step(definition, workflow.get_current_step(row, definition)) or {}
        document_id = workflow_step_document_id(step)
        if document_id != DocumentType.TRAINING_AGREEMENT:
            return
        agreements = normalize_selected_items(row.get("training_agreements"))
        if workflow_document_action(step, document_id) == "await_signature" and agreements and all(
            item.get("signature_valid") is True for item in agreements
        ):
            workflow.advance_after_action(
                row, definition,
                replaces_audit_operation_id=replaces_audit_operation_id,
            )

    def _record_document_workflow_event(
        self,
        submission: dict,
        *,
        previous_status: str,
        new_status: str,
        document_id: str,
    ) -> None:
        if not self.submission_repository or not hasattr(self.submission_repository, "record_workflow_event"):
            return
        source = "declaration_uploaded" if document_id == DocumentType.DECLARATION else "agreement_uploaded"
        try:
            self.submission_repository.record_workflow_event(
                self._submission_id(submission),
                {
                    "previous_status": previous_status,
                    "new_status": new_status,
                    "previous_step": "",
                    "new_step": source,
                    "actor_role": "participant",
                    "reason": source,
                    "source": source,
                },
            )
        except Exception:
            current_app.logger.warning(
                "Nie udalo sie zapisac historii uploadu dokumentu submission_id=%s source=%s.",
                self._submission_id(submission),
                source,
                exc_info=True,
            )

    def _audit(self, event_type: str, submission: dict, metadata: dict | None = None) -> None:
        if not self.audit_log_service:
            return
        self.audit_log_service.log_event(
            event_type,
            self._submission_id(submission),
            self._slug(submission),
            metadata=metadata or {},
        )

    def _require_metadata_record(self, recorded: bool, filename: str) -> None:
        if getattr(self.submission_repository, "supports_file_metadata", False) and not recorded:
            raise RuntimeError("Nie udalo sie zapisac metadanych dokumentu.")

    def _log_document_write(
        self,
        submission: dict,
        *,
        filename: str,
        document_type: str,
        storage_path: str,
        metadata_recorded: bool,
    ) -> None:
        row = self._row(submission)
        current_app.logger.info(
            "Document stored public_submission_id=%s internal_submission_id=%s "
            "document_type=%s file_saved=%s submission_file_created=%s.",
            self._submission_id(submission),
            row.get("id", ""),
            document_type,
            True,
            metadata_recorded,
        )

    def _storage_document_type(self, document_id: str) -> str | None:
        if document_id == DocumentType.DECLARATION:
            return "declaration"
        if document_id in {DocumentType.AGREEMENT, DocumentType.TRAINING_AGREEMENT}:
            return "agreement"
        return None

    def _document_metadata_type(self, document_id: str, *, signed: bool) -> str:
        if document_id == DocumentType.DECLARATION:
            return SubmissionDocumentType.SIGNED_DECLARATION if signed else SubmissionDocumentType.DECLARATION
        if document_id == DocumentType.TRAINING_AGREEMENT:
            return (
                SubmissionDocumentType.SIGNED_TRAINING_AGREEMENT
                if signed
                else SubmissionDocumentType.TRAINING_AGREEMENT
            )
        if document_id == DocumentType.AGREEMENT:
            return SubmissionDocumentType.SIGNED_AGREEMENT if signed else SubmissionDocumentType.AGREEMENT
        if document_id in {"", "form_submission"}:
            return SubmissionDocumentType.SIGNED_FORM_PDF if signed else SubmissionDocumentType.FORM_PDF
        return f"signed_{document_id}" if signed else document_id

    def composite_step(self, row, definition=None):
        from services.documents.document_workflow_service import has_document_workflow
        workflow = getattr(self, "workflow_service", None)
        if not workflow:
            return None
        definition = definition or workflow.definition_for(row)
        step = workflow._find_step(definition, workflow.get_current_step(row, definition)) or {}
        return step if has_document_workflow(definition, step) else None

    def workflow_upload_metadata_type(self, document_id, *, signer, signed):
        """Adapt lifecycle roles to the existing canonical document metadata types."""
        if signer == "office" and document_id in {DocumentType.AGREEMENT, DocumentType.TRAINING_AGREEMENT}:
            from services.office_signed_agreement_service import OFFICE_FINAL_TYPE
            return OFFICE_FINAL_TYPE
        return self._document_metadata_type(document_id, signed=signed)

    def composite_participant_signature_updates(self, row, step, data, filename, instance, verification):
        document_id = step["document_id"]
        updates = {}
        if document_id in {"declaration", "agreement", "training_agreement"}:
            target = None
            if instance:
                _, _, target = self._signed_document_target(row, document_id, instance)
            updates = self._signed_updates(row, document_id, filename, verification, True, True, target)
        if document_id == "declaration":
            updates["data_json"] = self.signed_declaration_snapshot(row, data, filename)
        return updates

    def record_composite_participant_signature(self, row, step, data, filename, instance, verification):
        """Keep existing declaration snapshots and per-training seat locks in their services."""
        document_id = step["document_id"]
        updates = self.composite_participant_signature_updates(
            row, step, data, filename, instance, verification
        )
        if instance and document_id in {"agreement", "training_agreement"}:
            from sqlalchemy import select
            from models import FormSubmission, SubmissionFile
            with self.submission_repository.session_factory() as db:
                model = db.execute(select(FormSubmission).where(FormSubmission.submission_id == row["submission_id"])).scalar_one()
                file = db.execute(select(SubmissionFile).where(SubmissionFile.public_submission_id == row["submission_id"], SubmissionFile.filename == filename, SubmissionFile.signed.is_(True))).scalar_one()
                current_app.extensions["services"].submission_training_service.synchronize_legacy(db, model)
                if not current_app.extensions["services"].submission_training_service.lock_for_agreement(db, model, instance, agreement_file_id=file.id):
                    raise ValueError("Nie znaleziono szkolenia przypisanego do umowy.")
                db.commit()
        if updates:
            self._update_submission(row, updates)

    def record_composite_office_signature(self, row, step, filename, instance):
        if not instance or step["document_id"] not in {"agreement", "training_agreement"}:
            return
        from sqlalchemy import select
        from models import FormSubmission, SubmissionFile, SubmissionTraining
        with self.submission_repository.session_factory() as db:
            model = db.execute(select(FormSubmission).where(FormSubmission.submission_id == row["submission_id"])).scalar_one()
            file = db.execute(select(SubmissionFile).where(SubmissionFile.public_submission_id == row["submission_id"], SubmissionFile.filename == filename)).scalar_one()
            current_app.extensions["services"].submission_training_service.synchronize_legacy(db, model)
            if not current_app.extensions["services"].submission_training_service.lock_for_agreement(db, model, instance, agreement_file_id=file.id):
                raise ValueError("Nie znaleziono szkolenia przypisanego do umowy.")
            training = db.execute(select(SubmissionTraining).where(SubmissionTraining.submission_id == model.id, SubmissionTraining.agreement_id == instance)).scalar_one()
            training.status = "agreement_signed_by_office"
            training.updated_at = datetime.now(timezone.utc)
            db.commit()

    @staticmethod
    def signed_declaration_snapshot(row, uploaded_bytes, signed_filename):
        data_json = dict(row.get("data_json") or {})
        data_json["_signed_declaration_snapshot"] = {
            "applicant_record_id": data_json.get("_applicant_record_id"),
            "applicant_record_ids": dict(data_json.get("_applicant_record_ids") or {}),
            "repeatable_groups": {key: [str(item.get("record_uuid") or item.get("id")) for item in value]
                for key, value in data_json.items() if isinstance(value, list) and value
                and all(isinstance(item, dict) and (item.get("record_uuid") or item.get("id")) for item in value)},
            "protected_data": {key: value for key, value in data_json.items() if not str(key).startswith("_")},
            "form_version_id": row.get("form_version_id"), "document_filename": signed_filename,
            "document_sha256": sha256(uploaded_bytes).hexdigest(), "signed_at": datetime.now(timezone.utc).isoformat(),
        }
        return data_json

    def _not_required_updates(self, document_id: str, form_config: Mapping[str, Any]) -> dict[str, str]:
        if document_id == DocumentType.DECLARATION:
            agreement_document = self.get_document_by_id(dict(form_config), DocumentType.AGREEMENT)
            training_document = self.get_document_by_id(dict(form_config), DocumentType.TRAINING_AGREEMENT)
            agreement_enabled = bool(
                (agreement_document and agreement_document.get("enabled", True))
                or (training_document and training_document.get("enabled", True))
            )
            return {
                "declaration_required": "Nie",
                "declaration_generated": "Nie",
                "process_status": (
                    ProcessStatus.AGREEMENT_READY.value
                    if agreement_enabled
                    else ProcessStatus.PARTICIPANT_ACCEPTED.value
                ),
            }
        return {f"{document_id}_required": "Nie"}

    def _generated_updates(self, document_id: str, filename: str) -> dict[str, str]:
        if document_id == DocumentType.DECLARATION:
            return {
                "declaration_required": "Tak",
                "declaration_generated": "Tak",
                "declaration_filename": filename,
                "process_status": ProcessStatus.DECLARATION_WAITING_FOR_SIGNATURE.value,
            }
        if document_id in {DocumentType.AGREEMENT, DocumentType.TRAINING_AGREEMENT}:
            return {
                "agreement_required": "Tak",
                "agreement_generated": "Tak",
                "agreement_filename": filename,
                "process_status": ProcessStatus.AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE.value,
            }
        # Additional documents are tracked by SubmissionFile, not ad-hoc
        # FormSubmission columns.
        return {}

    def _signed_document_target(self, row: dict, document_id: str, instance_id: str | None) -> tuple[str, str, dict | None]:
        return self.signed_document_service.build_target(row, document_id, instance_id)

    def _signed_updates(
        self,
        row: dict,
        document_id: str,
        signed_filename: str,
        verification: dict,
        is_signed: bool,
        is_valid: bool,
        update_target: dict | None,
    ) -> dict[str, Any]:
        return self.signed_document_service.build_updates(
            row,
            document_id,
            signed_filename,
            verification,
            is_signed,
            is_valid,
            update_target,
        )

    def _add_collection_context(self, context: dict, row: Mapping[str, Any]) -> None:
        selected_trainings = parse_training_snapshots(row.get("selected_trainings")) or normalize_selected_items(row.get("selected_trainings"))
        context["selected_trainings"] = selected_trainings
        context["selected_trainings_normalized"] = selected_trainings
        context["training_agreements"] = normalize_selected_items(row.get("training_agreements"))
        context["selected_trainings_total"] = sum(
            (parse_decimal_price(training.get("price")) or 0 for training in selected_trainings),
            parse_decimal_price("0") or 0,
        )
        context["selected_trainings_total_formatted"] = format_price_pln(context["selected_trainings_total"])


def normalize_text(value: Any) -> str:
    return str(value or "").strip()


def is_enabled(value: Any) -> bool:
    normalized = normalize_text(value).lower()
    return normalized in {"true", "1", "yes", "tak"}


def sanitize_filename_part(value: Any, fallback: str = "dokument") -> str:
    text = normalize_text(value)

    if not text:
        text = fallback

    text = text.replace(" ", "_")
    text = FILENAME_SAFE_PATTERN.sub("_", text)
    text = re.sub(r"_+", "_", text).strip("_")

    return text or fallback


def normalize_selected_items(value: Any) -> list[dict]:
    if value is None:
        return []
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return []
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError:
            return [normalize_selected_item(raw)]
        return normalize_selected_items(decoded)
    if isinstance(value, Mapping):
        return [normalize_selected_item(value)]
    if isinstance(value, list):
        normalized = []
        for item in value:
            normalized_item = normalize_selected_item(item)
            if normalized_item:
                normalized.append(normalized_item)
        return normalized
    return [normalize_selected_item(str(value))]


def normalize_selected_item(item: Any) -> dict:
    if item is None:
        return {}
    if isinstance(item, Mapping):
        normalized = dict(item)
        fallback = first_non_empty(
            normalized.get("name"),
            normalized.get("label"),
            normalized.get("value"),
            normalized.get("id"),
        )
    else:
        fallback = str(item or "").strip()
        normalized = {}
    if not fallback:
        return {}
    normalized.setdefault("name", fallback)
    normalized.setdefault("label", fallback)
    normalized.setdefault("value", fallback)
    return normalized


def first_non_empty(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def parse_json_list(value: str | list | None) -> list[dict]:
    return normalize_selected_items(value)


def serialize_json_list(items: list[dict]) -> str:
    return json.dumps(items, ensure_ascii=False)


def build_signed_filename(filename: str) -> str:
    return SignedDocumentService.build_signed_filename(filename)


def get_first_existing_value(row: Mapping[str, Any], field_names: list[str]) -> str:
    for field_name in field_names:
        value = normalize_text(row.get(field_name))

        if value:
            return value

    return ""


def get_participant_first_name(row: Mapping[str, Any]) -> str:
    return get_first_existing_value(
        row,
        [
            "first_name",
            "imie",
            "imiona",
            "imię",
            "Imię",
            "Imię (imiona)",
        ],
    )


def get_participant_last_name(row: Mapping[str, Any]) -> str:
    return get_first_existing_value(
        row,
        [
            "last_name",
            "nazwisko",
            "Nazwisko",
        ],
    )


def build_participant_name(row: Mapping[str, Any]) -> str:
    first_name = get_participant_first_name(row)
    last_name = get_participant_last_name(row)
    full_name = " ".join(part for part in [first_name, last_name] if part)

    return full_name or "Uczestnik"

def build_participant_address(row: Mapping[str, Any]) -> str:
    def get_value(key: str) -> str:
        return str(row.get(key) or "").strip()

    ulica = get_value("ulica")
    budynek = get_value("nr_budynku")
    lokal = get_value("nr_lokalu")
    kod = get_value("kod_pocztowy")
    miejscowosc = get_value("miejscowosc")

    numer = f"{budynek}/{lokal}" if budynek and lokal else budynek

    adres_ulicy = " ".join(filter(None, [
        f"ul. {ulica}" if ulica else "",
        numer,
    ]))

    adres_miejscowosci = " ".join(filter(None, [
        kod,
        miejscowosc,
    ]))

    return ", ".join(filter(None, [
        adres_ulicy,
        adres_miejscowosci,
    ]))

def get_project_documents_config(form_definition: Mapping[str, Any]) -> dict:
    process = form_definition.get("process") or {}

    if not isinstance(process, Mapping):
        process = {}

    documents = process.get("documents") or form_definition.get("documents") or {}

    if isinstance(documents, list):
        return {
            str(document.get("id") or ""): dict(document)
            for document in documents
            if isinstance(document, Mapping) and document.get("id")
        }

    if not isinstance(documents, Mapping):
        documents = {}

    return dict(documents)


def get_document_config(form_definition: Mapping[str, Any], document_type: str) -> dict:
    documents = get_project_documents_config(form_definition)
    raw_config = documents.get(document_type) or {}

    if not isinstance(raw_config, Mapping):
        raw_config = {}

    config = {**DEFAULT_DOCUMENT_CONFIG, **dict(raw_config)}
    config["enabled"] = bool(config.get("enabled"))
    config["signature_required"] = bool(config.get("signature_required", True))

    return config


def is_document_enabled(form_definition: Mapping[str, Any], document_type: str) -> bool:
    return bool(get_document_config(form_definition, document_type).get("enabled"))


def build_filename_from_pattern(pattern: str, row: Mapping[str, Any], fallback: str) -> str:
    if not pattern:
        return fallback

    values = {
        "first_name": sanitize_filename_part(get_participant_first_name(row), "Imie"),
        "last_name": sanitize_filename_part(get_participant_last_name(row), "Nazwisko"),
        "participant_name": sanitize_filename_part(build_participant_name(row), "Uczestnik"),
        "submission_id": sanitize_filename_part(row.get("submission_id"), "wniosek"),
        "training_id": sanitize_filename_part(row.get("training_id"), "szkolenie"),
        "training_name": sanitize_filename_part(row.get("training_name"), "szkolenie"),
        "agreement_sequence": sanitize_filename_part(row.get("agreement_sequence"), "1"),
        "generated_date": sanitize_filename_part(row.get("generated_date") or row.get("agreement_generated_at"), "data"),
    }

    try:
        filename = pattern.format(**values)
    except KeyError:
        return fallback

    filename = sanitize_filename_part(filename.replace(".pdf", ""), Path(fallback).stem)

    return f"{filename}.pdf"


def build_declaration_filename(row: Mapping[str, Any], config: Mapping[str, Any] | None = None) -> str:
    first_name = sanitize_filename_part(get_participant_first_name(row), "Imie")
    last_name = sanitize_filename_part(get_participant_last_name(row), "Nazwisko")
    fallback = f"{first_name}_{last_name}-deklaracja.pdf"

    return build_filename_from_pattern(normalize_text((config or {}).get("filename_pattern")), row, fallback)


def build_agreement_filename(row: Mapping[str, Any], config: Mapping[str, Any] | None = None) -> str:
    first_name = sanitize_filename_part(get_participant_first_name(row), "Imie")
    last_name = sanitize_filename_part(get_participant_last_name(row), "Nazwisko")
    fallback = f"{first_name}_{last_name}-umowa.pdf"

    return build_filename_from_pattern(normalize_text((config or {}).get("filename_pattern")), row, fallback)


def build_document_pdf_context(
    *,
    form_definition: dict,
    submission_id: str,
    row: Mapping[str, Any],
    submission_view: list[dict],
    consents_view: list[dict],
    pdf_image_url: str | None,
    document_type: str,
) -> dict:
    selected_trainings = parse_training_snapshots(row.get("selected_trainings"))
    selected_trainings_total = sum(
        (parse_decimal_price(training.get("price")) or 0 for training in selected_trainings),
        parse_decimal_price("0") or 0,
    )
    
    app_timezone = (
        current_app.config.get(
            "APP_TIMEZONE",
            "Europe/Warsaw",
        )
        if has_app_context()
        else "Europe/Warsaw"
    )

    local_now = datetime.now(timezone.utc).astimezone(
        ZoneInfo(app_timezone)
    )
        
    return {
        **dict(row),
        "form_definition": form_definition,
        "submission_id": submission_id,
        "participant_name": build_participant_name(row),
        "participant_address": build_participant_address(row),
        "submission": row,
        "submission_view": submission_view,
        "consents_view": consents_view,
        "pdf_image_url": pdf_image_url,
        "pdf_image_alt": form_definition.get("title", ""),
        "pdf_image_alignment": form_definition.get("logo_alignment", "left"),
        "pdf_image_width": form_definition.get("logo_width"),
        "pdf_image_is_logo": bool(form_definition.get("logo_url")),
        "document_type": document_type,
        "selected_trainings": selected_trainings,
        "selected_trainings_total": selected_trainings_total,
        "selected_trainings_total_formatted": format_price_pln(selected_trainings_total),
        "generated_at": local_now.strftime("%d.%m.%Y"),
        "generated_date": local_now.strftime("%Y-%m-%d"),
        "submission_date": row.get("created_at") or row.get("submission_date") or "",
        "project_name": form_definition.get("title", ""),
        "first_name": get_participant_first_name(row),
        "last_name": get_participant_last_name(row),
        "pesel": row.get("pesel", ""),
        "email": row.get("email", ""),
        "phone": row.get("phone") or row.get("telefon") or "",
    }


def remove_inline_logo_markup(template_html: str) -> str:
    from services.documents.pdf_render_service import remove_inline_logo_markup as service_remove_inline_logo_markup

    return service_remove_inline_logo_markup(template_html)


def prepare_document_template_html(template_html: str, context: Mapping[str, Any]) -> str:
    from services.documents.pdf_render_service import prepare_document_template_html as service_prepare_document_template_html

    return service_prepare_document_template_html(template_html, context)


def generate_document_pdf_bytes(
    *,
    app: Flask,
    template_name: str,
    context: dict,
    template_html: str | None = None,
) -> bytes:
    return render_document_pdf_bytes(
        app=app,
        template_name=template_name,
        template_html=template_html,
        context=context,
    )
