from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import PurePosixPath
from collections import Counter

from models import SubmissionDecision, SubmissionFile, SubmissionTraining, SubmissionWorkflowEvent
from services.nextcloud_storage import NextcloudStorageError
from services.process_service import ProcessStatus
from services.documents.pdf_revision_service import compare_pdf_revision
from services.signature_review_service import (
    PENDING_SIGNATURE_STATUS,
    REVIEW_OUTCOME,
    ReviewedSignatureUpload,
    finish_verification,
    is_pending,
    pending_review,
)
from services.signatures.detector import detect_pdf_signature, detection_message


SIGNED_BY_BENEFICIARY_TYPES = {"signed_agreement", "signed_training_agreement"}
OFFICE_FINAL_TYPE = "agreement_signed_by_office"
OFFICE_WAITING_STATUSES = {
    "agreement_uploaded_by_beneficiary",
    "agreement_waiting_for_office_signature",
    "agreement_signed_by_office",
    "locked",
}
INACTIVE_TRAINING_STATUSES = {
    "unselected",
    "cancelled",
    "cancelled_before_signed_agreement",
    "rejected",
    "inactive_without_signed_agreement",
}


class OfficeSignedAgreementError(ValueError):
    pass


@dataclass(frozen=True)
class OfficeSignedAgreementResult:
    found: bool
    folder: str
    expected_filenames: tuple[str, ...]
    message: str = ""
    decision_record: SubmissionDecision | None = None
    decision_status: str = ""
    final_status: str = ""
    checked_count: int = 0
    found_count: int = 0
    missing_filenames: tuple[str, ...] = ()
    already_confirmed: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    # Files stored for a manual signature check; the caller has to commit them.
    held_filenames: tuple[str, ...] = ()
    training_ids: tuple[str, ...] = ()


class OfficeSignedAgreementService:
    """Registers exact, per-training office-signed files already placed in Nextcloud."""

    def __init__(self, storage, verifier=detect_pdf_signature, *, source_match_required: bool = False) -> None:
        self._storage = storage
        self._verifier = verifier
        self._source_match_required = source_match_required

    @property
    def storage(self):
        return self._storage

    def check(
        self,
        db,
        form,
        submission,
        *,
        actor,
        training_key: str | None = None,
        email_requested: bool = False,
    ) -> OfficeSignedAgreementResult:
        from services.documents.document_workflow_service import is_document_step
        version = getattr(submission, "form_version", None)
        definition = (version.definition_json if version else {}) or {}
        current = getattr(submission, "workflow_step", None) or getattr(submission, "workflow_stage", None)
        if any(step.get("id") == current and is_document_step(step) for step in definition.get("workflow", {}).get("steps", [])):
            raise OfficeSignedAgreementError("Wgraj podpis urzędu w bieżącym etapie dokumentowym.")
        folder = self._folder(form)
        trainings = self._eligible_trainings(db, submission, training_key=training_key)
        if not trainings:
            raise OfficeSignedAgreementError("Nie znaleziono aktywnej umowy oczekującej na podpis urzędu.")
        pairs = [(training, self._beneficiary_filename(db, submission, training)) for training in trainings]
        expected = [filename for _, filename in pairs if filename]
        if not expected:
            raise OfficeSignedAgreementError("Nie znaleziono nazwy umowy podpisanej przez beneficjenta.")
        try:
            if not self.storage.exists(folder):
                return OfficeSignedAgreementResult(
                    False, folder, tuple(expected),
                    "Folder umów podpisanych przez urząd nie istnieje w Nextcloud.",
                    checked_count=len(pairs), missing_filenames=tuple(expected),
                )
            available = {name for name, is_directory in self.storage.list_children(folder)
                         if not is_directory} if hasattr(self.storage, "list_children") else None
        except NextcloudStorageError as exc:
            message = f"Nie udało się połączyć z Nextcloud: {type(exc).__name__}."
            return OfficeSignedAgreementResult(False, folder, tuple(expected), message, checked_count=len(pairs), errors=(message,))

        now = datetime.now(timezone.utc)
        previous_status = str(submission.process_status or "")
        previous_step = str(submission.workflow_step or "")
        found: list[str] = []
        missing: list[str] = []
        already: list[str] = []
        errors: list[str] = []
        held: list[str] = []
        changed_ids: list[str] = []
        changed_keys: list[str] = []
        conflicts = {filename for filename, count in Counter(expected).items() if count > 1}
        other_submission_names = db.query(SubmissionFile.filename).filter(
            SubmissionFile.form_slug == submission.form_slug,
            SubmissionFile.submission_id != submission.id,
            SubmissionFile.document_type.in_(SIGNED_BY_BENEFICIARY_TYPES),
            SubmissionFile.signed.is_(True),
            SubmissionFile.filename.in_(expected),
        ).all()
        conflicts.update(str(item[0]) for item in other_submission_names)
        reported_conflicts: set[str] = set()
        for training, filename in pairs:
            if not filename:
                errors.append(f"Brak nazwy umowy beneficjenta dla szkolenia {training.training_id}.")
                continue
            key = str(training.agreement_id or training.training_id)
            if filename in conflicts:
                if filename not in reported_conflicts:
                    errors.append(
                        f"Konflikt nazwy {filename}: więcej niż jedna umowa oczekuje tego samego pliku. Wymagana interwencja administratora."
                    )
                    reported_conflicts.add(filename)
                continue
            existing = db.query(SubmissionFile.id).filter(
                SubmissionFile.submission_id == submission.id,
                SubmissionFile.document_type == OFFICE_FINAL_TYPE,
                SubmissionFile.status == "signed",
                SubmissionFile.training_key.in_([key, training.training_id]),
            ).first()
            if training.status == "agreement_signed_by_office" or existing:
                already.append(filename)
                continue
            path = f"{folder}/{filename}"
            try:
                file_exists = filename in available if available is not None else self.storage.exists(path)
            except NextcloudStorageError as exc:
                errors.append(f"{filename}: {type(exc).__name__}")
                continue
            if not file_exists:
                missing.append(filename)
                continue
            source = self._beneficiary_file(db, submission, training)
            if not source or source.status != "signed" or not source.signed:
                errors.append(f"{filename}: brak zaakceptowanej umowy uczestnika")
                continue
            try:
                final_bytes = self.storage.read_bytes(path)
            except Exception as exc:
                errors.append(f"{filename}: odczyt pliku ({exc.__class__.__name__})")
                continue
            if not final_bytes.startswith(b"%PDF-"):
                errors.append(f"{filename}: plik nie jest dokumentem PDF")
                continue
            checksum = sha256(final_bytes).hexdigest()
            reviewed = self._reviewed_file(db, submission, key, checksum)
            if reviewed is not None and is_pending(reviewed):
                errors.append(f"{filename}: dokument czeka na sprawdzenie w szczegółach zgłoszenia")
                continue
            review = (reviewed.signature_validation_result or {}).get("manual_review") if reviewed is not None else None
            if review and review.get("status") == "rejected":
                errors.append(f"{filename}: ten plik został odrzucony; umieść w folderze poprawny plik")
                continue
            try:
                verification = dict(self._verifier(final_bytes))
                outcome = finish_verification(
                    verification,
                    uploaded_file=ReviewedSignatureUpload(final_bytes, filename, review) if review else None,
                    source_check=(lambda source=source: self._compare_source(source, final_bytes))
                    if self._source_match_required else None,
                )
            except Exception:
                verification = {}
                outcome = "VERIFICATION_ERROR"
            if outcome not in {"SIGNATURE_PRESENT", REVIEW_OUTCOME}:
                errors.append(f"{filename}: {detection_message(outcome)}")
                continue
            verification.setdefault("source_revision_match", None)
            verification.update(result=outcome, result_code=outcome,
                                assignment_status="EXACT_FILENAME_MATCH",
                                source_file_id=source.id)
            if outcome == REVIEW_OUTCOME:
                verification["manual_review"] = pending_review("office_folder")
                db.add(SubmissionFile(
                    submission_id=submission.id, public_submission_id=submission.submission_id,
                    form_slug=submission.form_slug, document_id="training_agreement",
                    document_type=OFFICE_FINAL_TYPE, file_role="final_signed_agreement",
                    storage_provider="nextcloud", filename=filename, original_filename=filename,
                    storage_path=path, mime_type="application/pdf", size_bytes=len(final_bytes),
                    checksum_sha256=checksum, signed=False, status="rejected",
                    signature_status=PENDING_SIGNATURE_STATUS, signature_validation_result=verification,
                    training_key=key, uploaded_by_source="office",
                ))
                held.append(filename)
                errors.append(f"{filename}: plik różni się od umowy uczestnika; sprawdź go w szczegółach zgłoszenia")
                continue
            db.add(SubmissionFile(
                submission_id=submission.id,
                public_submission_id=submission.submission_id,
                form_slug=submission.form_slug,
                document_id="training_agreement",
                document_type=OFFICE_FINAL_TYPE,
                file_role="final_signed_agreement",
                storage_provider="nextcloud",
                filename=filename,
                original_filename=filename,
                storage_path=path,
                mime_type="application/pdf",
                size_bytes=len(final_bytes),
                checksum_sha256=checksum,
                signed=True,
                status="signed",
                signature_status=str(verification.get("validation_status") or "present").lower(),
                signature_validation_result=verification,
                training_key=key,
                signed_at=now,
            ))
            training.status = "agreement_signed_by_office"
            training.updated_at = now
            found.append(filename)
            changed_ids.append(training.training_id)
            changed_keys.append(key)

        decision = None
        if found:
            pending = [
                item for item in db.query(SubmissionTraining).filter(
                    SubmissionTraining.submission_id == submission.id
                ).all()
                if item.status not in INACTIVE_TRAINING_STATUSES
                and item.status != "agreement_signed_by_office"
            ]
            final_status = (
                ProcessStatus.AGREEMENT_SIGNED_BY_OFFICE.value
                if not pending and not bool(getattr(form, "training_selection_open", True))
                else ProcessStatus.AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE.value
            )
            submission.process_status = final_status
            submission.workflow_step = final_status
            submission.agreement_signed_filename = found[0]
            submission.updated_at = now
            db.add(SubmissionWorkflowEvent(
                submission_id=submission.id,
                public_submission_id=submission.submission_id,
                form_slug=submission.form_slug,
                previous_status=previous_status,
                new_status=final_status,
                previous_step=previous_step,
                new_step=final_status,
                actor_id=getattr(actor, "id", None),
                actor_email=str(getattr(actor, "email", "") or ""),
                actor_role=str(getattr(actor, "role", "") or "admin"),
                reason="Odnaleziono finalne umowy w folderze Nextcloud podpisów urzędu.",
                source="agreement_signed_by_office",
                side_effects={"training_ids": changed_ids, "filenames": found},
                created_at=now,
            ))
            decision = SubmissionDecision(
                submission_id=submission.id,
                public_submission_id=submission.submission_id,
                form_slug=submission.form_slug,
                decision="office_agreement_found",
                justification=f"Odnaleziono finalne umowy: {', '.join(found)}.",
                officer_id=getattr(actor, "id", None),
                officer_email=str(getattr(actor, "email", "") or ""),
                previous_status=previous_status,
                target_status=final_status,
                email_requested=email_requested,
                email_sent=False,
                decided_at=now,
            )
            db.add(decision)
            db.flush()
        message = f"Znaleziono: {len(found)}, brakujące: {len(missing)}, już zatwierdzone: {len(already)}, błędy: {len(errors)}."
        return OfficeSignedAgreementResult(
            bool(found), folder, tuple(expected), message,
            decision_record=decision,
            decision_status=(ProcessStatus.AGREEMENT_SIGNED_BY_OFFICE.value if found else ""),
            final_status=(submission.process_status if found else ""),
            checked_count=len(pairs), found_count=len(found),
            missing_filenames=tuple(missing), already_confirmed=tuple(already),
            errors=tuple(errors), held_filenames=tuple(held), training_ids=tuple(changed_keys),
        )

    def _eligible_trainings(self, db, submission, *, training_key: str | None = None) -> list[SubmissionTraining]:
        rows = db.query(SubmissionTraining).filter(SubmissionTraining.submission_id == submission.id).all()
        eligible = [
            row for row in rows
            if row.status not in INACTIVE_TRAINING_STATUSES
            and (row.is_locked or row.status in OFFICE_WAITING_STATUSES or row.agreement_file_id)
        ]
        if training_key:
            key = str(training_key)
            eligible = [row for row in eligible if key in {row.training_id, str(row.agreement_id or "")}]
        return eligible

    @staticmethod
    def _beneficiary_file(db, submission, training: SubmissionTraining) -> SubmissionFile | None:
        if training.agreement_file_id:
            item = db.get(SubmissionFile, training.agreement_file_id)
            if (item and item.submission_id == submission.id and item.signed
                    and item.document_type in SIGNED_BY_BENEFICIARY_TYPES
                    and str(item.training_key or "") in {str(training.agreement_id or ""), training.training_id}):
                return item
        keys = [str(training.agreement_id or ""), training.training_id]
        item = db.query(SubmissionFile).filter(
            SubmissionFile.submission_id == submission.id,
            SubmissionFile.document_type.in_(SIGNED_BY_BENEFICIARY_TYPES),
            SubmissionFile.signed.is_(True),
            SubmissionFile.training_key.in_(keys),
        ).order_by(SubmissionFile.id.desc()).first()
        return item

    @staticmethod
    def _reviewed_file(db, submission, training_key: str, checksum: str) -> SubmissionFile | None:
        """The same bytes held earlier for a manual signature check."""
        files = db.query(SubmissionFile).filter(
            SubmissionFile.submission_id == submission.id,
            SubmissionFile.document_type == OFFICE_FINAL_TYPE,
            SubmissionFile.training_key == training_key,
            SubmissionFile.checksum_sha256 == checksum,
        ).order_by(SubmissionFile.id.desc())
        return next((file for file in files if (file.signature_validation_result or {}).get("manual_review")), None)

    def _compare_source(self, source: SubmissionFile, final_bytes: bytes) -> tuple:
        try:
            content = self.storage.read_bytes(source.storage_path)
        except Exception:
            return False, "ERROR", "DOCUMENT_READ_ERROR", ""
        if source.checksum_sha256 and sha256(content).hexdigest() != source.checksum_sha256:
            return False, "ERROR", "DOCUMENT_SOURCE_HASH_MISMATCH", ""
        matches, reason, method = compare_pdf_revision(content, final_bytes)
        return matches, "VALID" if matches else "INVALID", reason, method

    @classmethod
    def _beneficiary_filename(cls, db, submission, training: SubmissionTraining) -> str:
        item = cls._beneficiary_file(db, submission, training)
        return PurePosixPath(str(getattr(item, "filename", "") or "")).name

    def _folder(self, form) -> str:
        slug = str(getattr(form, "slug", "") or "").strip()
        if not slug:
            raise OfficeSignedAgreementError("Brak sluga formularza potrzebnego do zbudowania ścieżki Nextcloud.")
        if hasattr(self.storage, "office_signed_agreement_directory"):
            return self.storage.office_signed_agreement_directory(slug)
        output_dir = str(getattr(self.storage, "output_dir", "output") or "output").strip("/")
        return f"{output_dir}/{slug}/pdf/umowy/podpisane_przez_urząd"

    def folder_for_form(self, form) -> str:
        return self._folder(form)

    @staticmethod
    def _expected_files(db, submission) -> list[str]:
        rows = db.query(SubmissionFile.filename).filter(
            SubmissionFile.submission_id == submission.id,
            SubmissionFile.document_type.in_(SIGNED_BY_BENEFICIARY_TYPES),
            SubmissionFile.signed.is_(True),
        ).all()
        return list(dict.fromkeys(PurePosixPath(str(row[0] or "")).name for row in rows if str(row[0] or "").strip()))
