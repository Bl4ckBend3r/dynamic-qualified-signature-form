"""Officer decision on signed uploads that differ from the document handed out (SEC-030).

A file that matches is accepted by the step itself and never gets here.

Such a file is stored, but as ``rejected`` with ``manual_review.status == "pending"``. Every
existing query therefore keeps treating it as not accepted. Confirming replays the ordinary
upload with the stored bytes, so all the checks of the document step run again.
"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from typing import Any, Callable, Mapping

from sqlalchemy import select
from werkzeug.datastructures import FileStorage

from services.signatures.detector import signature_verification_result

REVIEW_OUTCOME = "SIGNATURE_REVIEW_REQUIRED"
PENDING_SIGNATURE_STATUS = "pending_review"
PENDING_MESSAGE = (
    "Plik różni się od dokumentu przygotowanego do podpisu. Dokument czeka na sprawdzenie przez pracownika urzędu. "
    "Nie musisz teraz nic robić."
)
ALREADY_PENDING_MESSAGE = "Przesłany dokument czeka na sprawdzenie przez urząd."
REJECTED_MESSAGE = "Urząd nie przyjął dokumentu. Podpisz dokument i wgraj go ponownie."
SOURCE_REASONS = {
    "DOCUMENT_REVISION_MISMATCH": "Treść pliku różni się od dokumentu przygotowanego do podpisu.",
}
DEFAULT_SOURCE_REASON = "Nie udało się porównać pliku z dokumentem przygotowanym do podpisu."


class ReviewedSignatureUpload(FileStorage):
    """Stored file replayed after an officer confirmed it; never built from a request."""

    def __init__(self, content: bytes, filename: str, review: Mapping[str, Any]) -> None:
        super().__init__(stream=BytesIO(content), filename=filename, content_type="application/pdf")
        self.signature_review = dict(review)


def review_of(uploaded_file: Any) -> dict[str, Any] | None:
    return uploaded_file.signature_review if isinstance(uploaded_file, ReviewedSignatureUpload) else None


def finish_verification(
    verification: dict[str, Any],
    *,
    uploaded_file: Any = None,
    source_check: Callable[[], tuple] | None = None,
) -> str:
    """Turn a detected signature into the outcome of the upload.

    A detected signature meets the technical condition of the step (``SIGNATURE_PRESENT``)
    and the workflow goes on as configured. It says nothing about the signature's validity.
    Only a file that differs from the document handed out for signing (SEC-030) is held.
    """
    outcome = signature_verification_result(verification)
    if outcome == "SIGNATURE_PRESENT" and source_check is not None:
        matches, status, reason, method = source_check()
        verification.update(
            source_revision_match=bool(matches), document_validation_status=status,
            document_reason_code=reason, document_comparison_method=method,
        )
        if not matches:
            verification.update(reason_code=reason, reason=SOURCE_REASONS.get(reason, DEFAULT_SOURCE_REASON))
            outcome = REVIEW_OUTCOME
    review = review_of(uploaded_file)
    if review and outcome in {"SIGNATURE_PRESENT", REVIEW_OUTCOME}:
        verification["manual_review"] = review
        outcome = "SIGNATURE_PRESENT"
    verification["result"] = outcome
    return outcome


def pending_review(flow: str) -> dict[str, str]:
    return {"status": "pending", "flow": flow}


def is_pending(file: Any) -> bool:
    result = file.get("signature_validation_result") if isinstance(file, Mapping) else file.signature_validation_result
    return ((result or {}).get("manual_review") or {}).get("status") == "pending"


def has_pending_review(files, *, document_id: str, training_key: str = "", signer: str = "participant") -> bool:
    return any(
        is_pending(file)
        and file.get("document_id") == document_id
        and str(file.get("training_key") or "") == str(training_key or "")
        and str(file.get("uploaded_by_source") or "participant") == signer
        for file in files
    )


class SignatureReviewService:
    """Confirms or rejects one held file; the caller checks the officer's permission."""

    def __init__(self, submission_repository, storage, audit_log_service) -> None:
        self.repository = submission_repository
        self.storage = storage
        self.audit = audit_log_service

    def decide(
        self,
        submission_pk: int,
        file_id: int,
        *,
        confirm: bool,
        reason: str,
        actor: Mapping[str, Any],
        accept: Callable[[dict, dict, ReviewedSignatureUpload], str],
        reopen: Callable[[dict, dict, str], None],
    ) -> None:
        """``accept`` replays the upload and returns an error text ('' = accepted).

        ``reopen`` lets the signer upload again after a rejection.
        """
        reason = str(reason or "").strip()[:1000]
        if not reason:
            raise ValueError("Podaj uzasadnienie decyzji o dokumencie.")
        file = self._pending_file(submission_pk, file_id)
        row = self.repository.get_by_id(file["public_submission_id"])
        review = {
            **file["signature_validation_result"]["manual_review"],
            "status": "confirmed" if confirm else "rejected",
            "reason": reason,
            "actor_id": actor.get("id"),
            "actor": str(actor.get("email") or ""),
            "decided_at": datetime.now(timezone.utc).isoformat(),
        }
        if confirm:
            content = self.storage.read_bytes(file["storage_path"])
            if sha256(content).hexdigest() != file["checksum_sha256"]:
                raise ValueError("Zapisany plik zmienił się od czasu przesłania. Nie można go przyjąć.")
            upload = ReviewedSignatureUpload(content, file["original_filename"] or file["filename"], review)
            error = accept(row, file, upload)
            if error:
                raise ValueError(error)
        else:
            reopen(row, file, reason)
        self._close(file_id, review)
        self.audit.log_event(
            "SIGNATURE_REVIEW_CONFIRMED" if confirm else "SIGNATURE_REVIEW_REJECTED",
            row["submission_id"], row["form_slug"], actor=str(actor.get("email") or "admin"),
            metadata={
                "file_id": file_id, "document_id": file["document_id"], "reason": reason,
                "checksum_sha256": file["checksum_sha256"],
                "signature_reason_code": file["signature_validation_result"].get("reason_code"),
            },
        )

    def _pending_file(self, submission_pk: int, file_id: int) -> dict[str, Any]:
        from models import SubmissionFile

        with self.repository.session_factory() as db:
            file = db.get(SubmissionFile, file_id)
            if file is None or file.submission_id != submission_pk:
                raise LookupError("Nie znaleziono dokumentu.")
            if not is_pending(file):
                raise ValueError("Ten dokument został już rozpatrzony.")
            return {column.key: getattr(file, column.key) for column in SubmissionFile.__table__.columns}

    def _close(self, file_id: int, review: Mapping[str, Any]) -> None:
        from models import SubmissionFile

        with self.repository.session_factory() as db:
            file = db.execute(
                select(SubmissionFile).where(SubmissionFile.id == file_id).with_for_update()
            ).scalar_one()
            if not is_pending(file):
                raise ValueError("Ten dokument został już rozpatrzony.")
            file.signature_validation_result = {**file.signature_validation_result, "manual_review": dict(review)}
            file.signature_status = f"review_{review['status']}"
            if review["status"] == "rejected":
                file.rejection_reason = str(review["reason"])
            db.commit()
