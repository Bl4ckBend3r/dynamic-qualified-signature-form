from __future__ import annotations

import logging
import tempfile
from hashlib import sha256
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

from flask import current_app, has_app_context

from services.documents.document_storage_service import DocumentStorageService
from services.submission_document_service import SubmissionDocumentService, SubmissionDocumentType
from services.process_service import has_pending_pdf_generation
from services.audit_log_service import pending_audit_state
from services.upload_validation import UploadValidationError, validate_pdf_upload
from services.signature_review_service import (
    ALREADY_PENDING_MESSAGE,
    PENDING_SIGNATURE_STATUS,
    REVIEW_OUTCOME,
    finish_verification,
    has_pending_review,
    pending_review,
    review_of,
)
from services.signatures.detector import (
    detect_pdf_signature,
    detection_message,
    resolve_signature_policy,
    signature_verification_result,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SignedSubmissionPdfUpload:
    signed_filename: str
    verification: Mapping[str, object]


class DocumentSigningService:
    def __init__(
        self,
        *,
        storage=None,
        submission_repository=None,
        submission_service=None,
        document_service=None,
        document_storage_service: DocumentStorageService | None = None,
        submission_document_service: SubmissionDocumentService | None = None,
        verifier: Callable[[Path], Mapping[str, object]] = detect_pdf_signature,
    ) -> None:
        self.storage = storage
        self.submission_repository = submission_repository
        self.submission_service = submission_service
        self.document_service = document_service
        self.document_storage_service = document_storage_service or DocumentStorageService()
        self.submission_document_service = submission_document_service or SubmissionDocumentService(
            submission_repository=submission_repository,
            storage=storage,
        )
        self.verifier = verifier

    def upload_signed_submission_pdf(
        self,
        *,
        slug: str,
        submission_id: str,
        uploaded_file,
        temp_dir: str | Path,
    ) -> SignedSubmissionPdfUpload:
        if not uploaded_file or not uploaded_file.filename:
            raise ValueError("Nie wybrano pliku PDF.")
        if not self.storage or not self.submission_repository or not self.submission_service:
            raise RuntimeError("DocumentSigningService is not configured.")
        if hasattr(self.submission_repository, "get_by_id"):
            submission = self.submission_repository.get_by_id(submission_id)
            if has_pending_pdf_generation(submission):
                raise ValueError("Dokument PDF nie jest jeszcze gotowy do podpisania.")
            if pending_audit_state(submission):
                raise ValueError("Poprzednia operacja oczekuje na zapis obowiązkowego audytu.")
            if isinstance(submission, dict) and str(submission.get("signed_pdf_filename") or "").strip():
                # Podpisany plik jest dowodem w sprawie: bez nadpisywania po przesłaniu.
                raise ValueError("Podpisany plik został już przesłany. Zmiana wymaga kontaktu z biurem projektu.")

        signed_pdf_filename = self.submission_service.build_signed_pdf_filename(slug, submission_id)
        uploaded_bytes = uploaded_file.read()
        try:
            validate_pdf_upload(uploaded_file.filename, uploaded_bytes, getattr(uploaded_file, "mimetype", None))
        except UploadValidationError as exc:
            raise ValueError(str(exc)) from exc

        if review_of(uploaded_file) is None and has_pending_review(
            self.submission_document_service.list_documents(submission_id), document_id="form_submission",
        ):
            raise ValueError(ALREADY_PENDING_MESSAGE)
        verification = self.verify_uploaded_pdf(uploaded_bytes, temp_dir)
        outcome = finish_verification(
            verification, uploaded_file=uploaded_file,
            source_check=self._submission_source_check(slug, submission_id, uploaded_bytes),
        )
        held = outcome == REVIEW_OUTCOME and self.can_hold
        if held:
            verification["manual_review"] = pending_review("submission_pdf")
            verification["result_code"] = outcome
        elif outcome != "SIGNATURE_PRESENT":
            self._record_verification_rejection(str(verification.get("reason_code") or outcome).lower())
            if outcome == "VERIFICATION_ERROR":
                raise ValueError(detection_message(outcome))
            if outcome == "NO_SIGNATURE":
                raise ValueError(detection_message(outcome))
            raise ValueError(str(verification.get("reason")))  # Another document, and nobody could decide.

        with self.document_storage_service.transactional_pdf_write(
            storage=self.storage,
            slug=slug,
            filename=signed_pdf_filename,
            document_bytes=uploaded_bytes,
            document_type=None,
            signed=True,
        ) as storage_path:
            recorded = self.submission_document_service.record_document_metadata(
                submission_id=submission_id,
                form_slug=slug,
                filename=signed_pdf_filename,
                file_bytes=uploaded_bytes,
                document_id="form_submission",
                document_type=SubmissionDocumentType.SIGNED_FORM_PDF,
                original_filename=str(uploaded_file.filename or ""),
                signed=not held,
                status="rejected" if held else "signed",
                signed_at=datetime.now(timezone.utc),
                signature_status=PENDING_SIGNATURE_STATUS if held else str(
                    verification.get("validation_status") or "INDETERMINATE").lower(),
                signature_validation_result=verification,
                storage_path=storage_path,
                storage=self.storage,
                uploaded_by_source="participant",
            )
            if getattr(self.submission_repository, "supports_file_metadata", False) and not recorded:
                raise RuntimeError("Nie udalo sie zapisac metadanych podpisanego dokumentu.")
        if held:
            return SignedSubmissionPdfUpload(signed_filename="", verification=verification)
        logger.info("document_signature_verified", extra={"event": "document_signature_verified", "operation": "signature_verification"})
        self.submission_repository.update(submission_id, {"signed_pdf_filename": signed_pdf_filename})
        return SignedSubmissionPdfUpload(
            signed_filename=signed_pdf_filename,
            verification=verification,
        )

    @property
    def can_hold(self) -> bool:
        """Files can wait for an officer only where their metadata is stored in the database."""
        return bool(getattr(self.submission_repository, "supports_file_metadata", False)
                    and getattr(self.submission_repository, "session_factory", None))

    def _submission_source_check(self, slug, submission_id, uploaded_bytes):
        repository = self.submission_repository
        if (not self.document_service or not hasattr(repository, "get_by_id")
                or not has_app_context() or not current_app.config.get("DOCUMENT_SOURCE_MATCH_REQUIRED", True)):
            return None
        row = repository.get_by_id(submission_id)
        source = str((row or {}).get("pdf_filename") or "").strip() if isinstance(row, dict) else ""
        if not source:
            return None
        return lambda: self.document_service.compare_signed_revision(row, source, uploaded_bytes, signed=False)

    def upload_signed_document(
        self,
        *,
        submission: dict,
        document_id: str,
        uploaded_file,
        instance_id: str | None = None,
    ) -> dict:
        if not self.document_service:
            raise RuntimeError("DocumentSigningService document_service is not configured.")
        return self.document_service.upload_signed_document(
            submission,
            document_id,
            uploaded_file,
            instance_id=instance_id,
        )

    def verify_stored_pdf(self, pdf_bytes, temp_dir, *, storage, slug, filename, storage_path):
        """Report signature presence and storage integrity independently."""
        diagnostics = {"upload_sha256": sha256(pdf_bytes).hexdigest(), "storage_sha256": None}
        verification = self.verify_uploaded_pdf(pdf_bytes, temp_dir)
        try:
            stored = self.document_storage_service.read_document_bytes(storage=storage, slug=slug,
                filename=filename, metadata={"storage_path": storage_path}, strict_metadata=True)
        except Exception:
            return {**verification, **diagnostics, "storage_status": "ERROR", "storage_reason_code": "STORAGE_READ_ERROR"}
        diagnostics["storage_sha256"] = sha256(stored).hexdigest()
        if diagnostics["storage_sha256"] != diagnostics["upload_sha256"]:
            return {**verification, **diagnostics, "storage_status": "ERROR", "storage_reason_code": "UPLOAD_STORAGE_HASH_MISMATCH"}
        verification.update(diagnostics)
        verification["storage_status"] = "VERIFIED"
        return verification

    def verify_uploaded_pdf(self, pdf_bytes, temp_dir):
        """Run the configured verifier on the uploaded PDF and classify its result."""
        try:
            verification = dict(self._verify_pdf(pdf_bytes, temp_dir))
        except Exception:
            verification = {"validation_status": "ERROR", "reason_code": "VERIFIER_EXCEPTION"}
        verification.update(resolve_signature_policy(verification))
        outcome = signature_verification_result(verification)
        verification["result"] = outcome
        return verification


    def _verify_pdf(self, pdf_bytes: bytes, temp_dir: str | Path) -> Mapping[str, object]:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False, dir=temp_dir) as tmp_signed:
            tmp_signed_path = Path(tmp_signed.name)
            tmp_signed.write(pdf_bytes)
        verifier_digest = None
        try:
            verifier_digest = sha256(tmp_signed_path.read_bytes()).hexdigest()
            if verifier_digest != sha256(pdf_bytes).hexdigest():
                return {"validation_status": "ERROR", "reason_code": "VERIFIER_INPUT_HASH_MISMATCH", "verifier_sha256": verifier_digest}
            metrics = current_app.extensions.get("observability_metrics") if has_app_context() else None
            if metrics is None:
                result = self.verifier(tmp_signed_path)
            else:
                with metrics.operation("signature_verification", "pdf"):
                    result = self.verifier(tmp_signed_path)
            return {**result, "verifier_sha256": verifier_digest}
        except Exception:
            return {"validation_status": "ERROR", "reason_code": "VERIFIER_EXCEPTION", "verifier_sha256": verifier_digest}
        finally:
            tmp_signed_path.unlink(missing_ok=True)

    @staticmethod
    def _record_verification_rejection(reason: str) -> None:
        if not has_app_context():
            return
        metrics = current_app.extensions.get("observability_metrics")
        if metrics is not None:
            metrics.operation_failures.labels(operation="signature_verification", kind="pdf").inc()
        current_app.logger.warning(
            "document_signature_verification_failed",
            extra={
                "event": "document_signature_verification_failed",
                "operation": "signature_verification",
                "failure_reason": reason,
            },
        )
