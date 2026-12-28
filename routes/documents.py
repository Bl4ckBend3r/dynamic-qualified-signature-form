from __future__ import annotations

# Thin HTTP adapter for document routes.
# Business logic lives in services/documents/*.
# Keep as a single module until route-package split is proven safe.

import json
import logging
import re
import unicodedata
from copy import deepcopy
from io import BytesIO
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from werkzeug.exceptions import HTTPException
from sqlalchemy import select
from database import create_session_factory
from form_loader import values_for_rerender
from models import Form, FormSubmission, FormVersion, SubmissionFile, SubmissionTraining
from services.document_service import DocumentType
from services.audit_log_service import AuditPendingError
from services.submission_training_service import TrainingSelectionError
from services.submission_document_service import SubmissionDocumentType
from services.process_service import ProcessStatus, build_process_state, has_pending_pdf_generation
from services.public_submission_status_service import build_public_submission_status
from services.training_agreement_service import get_training_selection_field
from services.training_availability_service import TrainingAvailabilityService
from services.workflow_service import workflow_status_label
from services.signature_review_service import PENDING_MESSAGE
from services.signatures.detector import verify_signed_pdf
from routes.participant_access import (
    participant_credential,
    resolve_participant_submission_access,
    require_participant_submission_access,
    require_public_csrf,
)

logger = logging.getLogger(__name__)

bp = Blueprint("documents", __name__)

_SIGNED_AGREEMENT_SUFFIX = re.compile(r"(?:podpisana|podpisany|signed)$")


def _agreement_filename_key(filename: str) -> str:
    stem = Path(Path(str(filename or "").replace("\\", "/")).name).stem
    normalized = unicodedata.normalize("NFD", stem.casefold())
    normalized = "".join(character for character in normalized if unicodedata.category(character) != "Mn")
    compact = re.sub(r"[^a-z0-9]+", "", normalized)
    return _SIGNED_AGREEMENT_SUFFIX.sub("", compact)

def get_services():
    return current_app.extensions["services"]


def storage():
    return get_services().storage


def get_form_config(slug: str, submission_id: str | None = None) -> dict | None:
    services = get_services()
    if current_app.config.get("DATABASE_URL"):
        session_factory = create_session_factory(current_app.config["DATABASE_URL"])
        with session_factory() as db:
            form = db.execute(select(Form).where(Form.slug == slug, Form.is_active.is_(True))).scalar_one_or_none()
            if not form:
                return None
            if submission_id:
                submission = db.execute(
                    select(FormSubmission).where(FormSubmission.submission_id == submission_id)
                ).scalar_one_or_none()
                if submission and submission.form_slug == slug:
                    version = services.form_version_service.resolve_for_submission(db, submission)
                    if version:
                        return services.form_config_service.normalize_form_config(version.definition_json or {})
                    return None
            published = services.form_version_service.resolve_published(db, form.id)
            if published:
                return services.form_config_service.normalize_form_config(published.definition_json or {})
            if services.form_version_service.has_versions(db, form.id):
                return None
            return services.form_config_service.normalize_form_config(form.definition_json or {})
    return services.form_config_service.get_form_config(services.storage, slug)


def get_submission_context(submission_id: str) -> dict | None:
    services = get_services()
    return services.submission_service.get_submission_context(
        submission_id,
        form_config_service=services.form_config_service,
        storage=services.storage,
    )


def get_document(form_config: dict, document_id: str) -> dict:
    document = get_services().document_service.get_document_by_id(form_config, document_id)
    return document or {"id": document_id, "enabled": False}


def _signature_error(result: dict) -> str:
    reason = str((result.get("verification") or {}).get("reason") or "Nie przyjęto dokumentu.")
    return f"{reason} Podpisz dokument i wgraj go ponownie."


def _upload_flash_category(result: dict) -> str:
    return "success" if result["is_valid"] else "warning" if result.get("pending_review") else "error"


def accept_reviewed_document(row: dict, file: dict, upload) -> str:
    """Replay a held upload after an officer confirmed its signature; '' means accepted."""
    services = get_services()
    submission_id, slug = row["submission_id"], row["form_slug"]
    flow = file["signature_validation_result"]["manual_review"]["flow"]
    if flow == "office_folder":
        return ""  # The next folder check finds the confirmation by checksum.
    if flow in {"workflow", "version_gap"}:
        definition = get_form_config(slug, submission_id) or {}
        workflow = services.document_service.document_workflow
        if flow == "version_gap":
            result = workflow.upload_version_gap(
                row, definition, file["document_id"], upload, training_key=file["training_key"])
        else:
            result = workflow.upload(
                row, definition, file["workflow_step_at_upload"], upload, document_id=file["document_id"],
                instance=file["training_key"], signer=file["uploaded_by_source"],
                actor={"id": upload.signature_review["actor_id"], "email": upload.signature_review["actor"]})
        return "" if result["is_valid"] else result["message"]
    if flow == "submission_pdf":
        accepted = services.document_signing_service.upload_signed_submission_pdf(
            slug=slug, submission_id=submission_id, uploaded_file=upload, temp_dir=current_app.config["TEMP_DIR"])
        return "" if accepted.signed_filename else PENDING_MESSAGE
    submission = get_submission_context(submission_id)
    if submission is None:
        raise ValueError("Nie znaleziono zgłoszenia.")
    if file["document_id"] != DocumentType.TRAINING_AGREEMENT:
        result = services.document_signing_service.upload_signed_document(
            submission=submission, document_id=file["document_id"], uploaded_file=upload)
        if result["is_valid"] and file["document_id"] == DocumentType.DECLARATION:
            _open_training_selection_stage(submission_id, slug)
        return "" if result["is_valid"] else _signature_error(result)
    operation_token = ""
    try:
        operation_token = _claim_training_agreement_upload(submission_id, file["training_key"])
        result = services.document_signing_service.upload_signed_document(
            submission=submission, document_id=file["document_id"], uploaded_file=upload,
            instance_id=file["training_key"])
        if not result["is_valid"]:
            return _signature_error(result)
        marker = _lock_submission_training(submission_id, file["training_key"], result, operation_token)
    finally:
        _release_training_agreement_upload(submission_id, operation_token)
    if marker:
        try:
            _complete_training_agreement_audit(submission_id, marker)
        except AuditPendingError:
            # The agreement is accepted; the pending audit is shown and retried in the panel.
            logger.warning("reviewed_agreement_audit_pending submission_id=%s", submission_id)
    return ""


def documents_to_sign_url(submission_id: str | None = None, token: str | None = None) -> str:
    if submission_id:
        return url_for(
            "documents.documents_to_sign",
            submission_id=submission_id,
            token=str(token or request.values.get("access_token") or request.values.get("token") or "").strip() or None,
        )
    return url_for("documents.documents_to_sign")


def send_participant_agreement_signed_notification(
    *,
    services,
    slug: str,
    submission_id: str,
    agreement_id: str | None,
    upload_result: dict,
) -> list[dict]:
    return services.agreement_flow_service.send_participant_agreement_signed_notification(
        services=services,
        slug=slug,
        submission_id=submission_id,
        agreement_id=agreement_id,
        upload_result=upload_result,
        get_submission_context=get_submission_context,
        get_form_config=get_form_config,
    )


def build_declaration_form_definition(declaration_config: dict) -> dict:
    return get_services().declaration_flow_service.build_declaration_form_definition(declaration_config)


def build_additional_fields_definition(form_config: dict, row: dict | None = None) -> dict:
    flow = get_services().declaration_flow_service
    step = flow._row_availability_step(form_config, row) if row is not None else None
    return flow.build_additional_fields_definition(form_config, step)


def additional_fields_completed(row: dict) -> bool:
    return get_services().declaration_flow_service.additional_fields_completed(row)


def requires_additional_fields(form_config: dict, row: dict) -> bool:
    return get_services().declaration_flow_service.requires_additional_fields(form_config, row)


def form_config_with_training_adapter(form_config: dict) -> tuple[dict, dict]:
    services = get_services()
    return services.agreement_flow_service.form_config_with_training_adapter(
        form_config=form_config,
        document_service=services.document_service,
    )


def _claim_training_agreement_upload(submission_id: str, agreement_id: str) -> str:
    if not current_app.config.get("DATABASE_URL"):
        return ""
    repository = get_services().submission_repository
    token = str(uuid4())
    claimed = repository.claim_submission_document_operation(
        submission_id,
        f"training-agreement-upload:{agreement_id}",
        token,
    )
    if not claimed:
        raise AuditPendingError(
            "Dokument jest już przetwarzany albo zgłoszenie oczekuje na zapis obowiązkowego audytu."
        )
    return token


def _release_training_agreement_upload(submission_id: str, token: str) -> None:
    if token:
        get_services().submission_repository.release_document_operation(submission_id, token)


def _lock_submission_training(
    submission_id: str,
    agreement_id: str,
    upload_result: dict,
    operation_token: str,
) -> dict | None:
    database_url = current_app.config.get("DATABASE_URL")
    if not database_url:
        return None
    session_factory = create_session_factory(database_url)
    with session_factory() as db:
        candidate = db.execute(
            select(FormSubmission).where(FormSubmission.submission_id == submission_id)
        ).scalar_one_or_none()
        if not candidate:
            return None
        db.execute(select(Form).where(Form.slug == candidate.form_slug).with_for_update()).scalar_one_or_none()
        submission = db.execute(
            select(FormSubmission)
            .where(FormSubmission.id == candidate.id)
            .with_for_update()
        ).scalar_one()
        agreement_file = db.execute(
            select(SubmissionFile)
            .where(
                SubmissionFile.public_submission_id == submission_id,
                SubmissionFile.training_key == agreement_id,
                SubmissionFile.signed.is_(True),
                SubmissionFile.filename == str(upload_result.get("signed_filename") or ""),
            )
            .order_by(SubmissionFile.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if agreement_file is None:
            raise RuntimeError("Nie znaleziono metadanych podpisanej umowy.")
        try:
            marker = get_services().submission_training_service.lock_for_agreement_with_required_audit(
                db,
                submission,
                agreement_id,
                agreement_file=agreement_file,
                verification=dict(upload_result.get("verification") or {}),
                submission_updates=dict(upload_result.get("updates") or {}),
                operation_token=operation_token,
                audit_log_service=get_services().audit_log_service,
            )
            db.commit()
            return marker
        except TrainingSelectionError:
            db.rollback()
            if agreement_file.id:
                rejected_file = db.get(SubmissionFile, agreement_file.id)
                if rejected_file:
                    rejected_file.status = "rejected_no_capacity"
                    rejected_file.signed = False
                    db.commit()
            raise


def _complete_training_agreement_audit(submission_id: str, marker: dict) -> None:
    services = get_services()
    try:
        services.audit_log_service.write_pending(marker)
        if not services.submission_repository.mark_required_audit_complete(
            submission_id,
            str(marker.get("operation_id") or ""),
        ):
            raise RuntimeError("Nie znaleziono zgłoszenia podczas zwalniania markera audytu.")
    except Exception as exc:
        logger.error(
            "training_agreement_required_audit_failed submission_id=%s error_type=%s",
            submission_id,
            type(exc).__name__,
        )
        raise AuditPendingError(
            "Umowa została przyjęta i miejsce zablokowane, ale obowiązkowy audyt oczekuje na ponowienie przez administratora."
        ) from exc
    try:
        continuation = dict(marker.get("continuation") or {})
        continuation["_audit_operation_id"] = str(marker.get("operation_id") or "")
        services.document_service.resume_training_agreement_upload(submission_id, continuation)
        if not services.submission_repository.clear_required_audit(
            submission_id,
            str(marker.get("operation_id") or ""),
        ):
            raise RuntimeError("Nie znaleziono zgłoszenia podczas kończenia kontynuacji audytu.")
    except Exception as exc:
        logger.exception(
            "training_agreement_post_audit_continuation_failed submission_id=%s error_type=%s",
            submission_id,
            type(exc).__name__,
        )
        raise AuditPendingError(
            "Obowiązkowy audyt zapisano, ale dalszy workflow lub powiadomienie wymaga interwencji administratora."
        ) from exc


def _training_agreement_upload_state(submission_id: str, agreement_id: str) -> tuple[str, bool]:
    database_url = current_app.config.get("DATABASE_URL")
    if not database_url:
        return "", False
    session_factory = create_session_factory(database_url)
    with session_factory() as db:
        submission = db.execute(
            select(FormSubmission).where(FormSubmission.submission_id == submission_id)
        ).scalar_one_or_none()
        if not submission:
            return "", False
        rows = db.execute(
            select(SubmissionTraining).where(SubmissionTraining.submission_id == submission.id)
        ).scalars().all()
        row = next(
            (
                item for item in rows
                if str(agreement_id) in {str(item.agreement_id or ""), str(item.training_id or "")}
            ),
            None,
        )
        if not row:
            return "", False
        already_uploaded = bool(
            row.is_locked
            or row.agreement_file_id
            or row.signed_agreement_uploaded_at
            or row.status in {
                "agreement_uploaded_by_beneficiary",
                "agreement_waiting_for_office_signature",
                "agreement_signed_by_office",
                "locked",
            }
        )
        return str(row.status or ""), already_uploaded


def _mark_training_agreement_downloaded(
    submission_id: str,
    agreement_key: str,
    filename: str,
) -> bool:
    database_url = current_app.config.get("DATABASE_URL")
    if not database_url:
        return False
    session_factory = create_session_factory(database_url)
    with session_factory() as db:
        submission = db.execute(
            select(FormSubmission).where(FormSubmission.submission_id == submission_id)
        ).scalar_one_or_none()
        if not submission:
            return False
        changed = get_services().submission_training_service.mark_agreement_downloaded(
            db,
            submission,
            agreement_key,
            filename=filename,
        )
        if changed:
            db.commit()
        return changed


def _associate_generated_training_agreements(
    submission_id: str, agreements: list[dict]
) -> None:
    database_url = current_app.config.get("DATABASE_URL")
    if not database_url or not agreements:
        return
    session_factory = create_session_factory(database_url)
    with session_factory() as db:
        submission = db.execute(
            select(FormSubmission).where(FormSubmission.submission_id == submission_id)
        ).scalar_one_or_none()
        if submission:
            get_services().submission_training_service.associate_generated_agreements(
                db, submission, agreements
            )
            db.commit()


def _enrich_training_agreement_states(submission: dict) -> None:
    database_url = current_app.config.get("DATABASE_URL")
    if not database_url:
        return
    raw = (submission.get("row") or {}).get("training_agreements")
    if isinstance(raw, str):
        try:
            agreements = json.loads(raw)
        except json.JSONDecodeError:
            return
    else:
        agreements = raw
    if not isinstance(agreements, list):
        return
    session_factory = create_session_factory(database_url)
    with session_factory() as db:
        model = db.execute(
            select(FormSubmission).where(FormSubmission.submission_id == submission.get("submission_id"))
        ).scalar_one_or_none()
        if not model:
            return
        get_services().submission_training_service.synchronize_legacy(db, model)
        rows = db.execute(
            select(SubmissionTraining).where(SubmissionTraining.submission_id == model.id)
        ).scalars().all()
        office_files = db.execute(
            select(SubmissionFile).where(
                SubmissionFile.submission_id == model.id,
                SubmissionFile.document_type == "agreement_signed_by_office",
                SubmissionFile.status == "signed",
            )
        ).scalars().all()
        office_filenames = {
            (str(item.training_key or ""), item.filename) for item in office_files
            if (item.signature_validation_result or {}).get("assignment_status") == "EXACT_FILENAME_MATCH"
        }
        associated_files = {
            item.id: item
            for item in db.execute(
                select(SubmissionFile).where(
                    SubmissionFile.id.in_([row.agreement_file_id for row in rows if row.agreement_file_id])
                )
            ).scalars().all()
        } if any(row.agreement_file_id for row in rows) else {}
        by_key = {
            key: row
            for row in rows
            for key in {str(row.agreement_id or ""), str(row.training_id or "")}
            if key
        }
        active_agreements = []
        for agreement in agreements:
            if not isinstance(agreement, dict):
                continue
            key = str(agreement.get("id") or agreement.get("training_id") or "")
            row = by_key.get(key)
            if not row:
                continue
            if get_services().submission_training_service.agreement_stage(row.status) is None:
                continue
            if row.status == "selected" and not row.agreement_id:
                # The JSON mirror can still contain an older generation.
                continue
            signed_file = associated_files.get(row.agreement_file_id)
            signed_filename = str(getattr(signed_file, "filename", "") or
                                  (agreement.get("signed_filename") if row.is_locked else "") or "")
            current_stage = get_services().submission_training_service.agreement_stage(row.status)
            agreement.update(
                participant_status=row.status,
                participant_status_label=get_services().submission_training_service.agreement_stage_label(row.status),
                agreement_stage=current_stage,
                is_locked=bool(row.is_locked),
                locked_at=row.locked_at.isoformat() if row.locked_at else "",
                agreement_downloaded=bool(row.agreement_downloaded_at),
                signature_valid=current_stage in {"awaiting_office", "office_signed"},
                signed_filename=signed_filename,
                office_signed_filename=(
                    signed_filename
                    if current_stage == "office_signed" and
                    (str(row.agreement_id or row.training_id), signed_filename) in office_filenames
                    else ""
                ),
            )
            active_agreements.append(agreement)
        db.commit()
        submission["row"]["training_agreements"] = active_agreements


def _open_training_selection_stage(submission_id: str, slug: str) -> bool:
    definition = get_form_config(slug, submission_id) or {}
    if definition.get("workflow", {}).get("flow_mode") == "explicit":
        return False
    database_url = current_app.config.get("DATABASE_URL")
    if not database_url:
        return False
    session_factory = create_session_factory(database_url)
    with session_factory() as db:
        form = db.execute(select(Form).where(Form.slug == slug)).scalar_one_or_none()
        submission = db.execute(
            select(FormSubmission).where(FormSubmission.submission_id == submission_id)
        ).scalar_one_or_none()
        if form is None or submission is None:
            return False
        if not get_services().submission_training_service.open_selection_stage(
            db,
            form,
            submission,
        ):
            return False
        db.commit()
        return True


@bp.route("/submissions/<submission_id>/trainings", methods=["GET", "POST"])
def training_selection(submission_id: str):
    database_url = current_app.config.get("DATABASE_URL")
    if not database_url:
        abort(404)

    access = require_participant_submission_access(submission_id)
    token = access.credential
    session_factory = create_session_factory(database_url)
    with session_factory() as db:
        submission = db.execute(
            select(FormSubmission).where(FormSubmission.submission_id == submission_id)
        ).scalar_one_or_none()
        if submission is None or submission.form_slug != access.submission["form_slug"]:
            abort(404)

        form = db.execute(select(Form).where(Form.slug == submission.form_slug)).scalar_one_or_none()
        if form is None:
            abort(404)
        if request.method == "POST":
            require_public_csrf()
            # Serialize with recruitment/catalog changes and document signing.
            db.refresh(form, with_for_update=True)
            db.refresh(submission, with_for_update=True)
        services = get_services()
        definition = services.form_version_service.public_definition_for_submission(db, form, submission)
        if definition is None:
            abort(404)
        field = services.submission_training_service.selection_field(form, definition or {})
        if field is None:
            abort(404)
        if not services.submission_training_service.is_training_selection_unlocked(form, submission):
            abort(403)

        availability = TrainingAvailabilityService(
            services.submission_repository
        ).availability_for_field(
            form_slug=form.slug,
            field=field,
            current_submission_id=submission.submission_id,
        )
        error = None
        status_code = 200
        if request.method == "POST":
            if not services.submission_training_service.can_select(form, submission, field):
                error = "Wybór szkoleń dla tego formularza został zamknięty."
                status_code = 409
            else:
                try:
                    services.submission_training_service.save_public(
                        db,
                        form,
                        submission,
                        field,
                        request.form.getlist(str(field.get("name") or "selected_trainings")),
                        availability=availability,
                        definition=definition or {},
                        document_workflow=services.document_service.document_workflow,
                    )
                    if (submission.data_json or {}).get("_form_version_upgrade"):
                        services.form_version_service.refresh_submission_completion(db, submission)
                    db.commit()
                    flash("Wybór szkoleń został zapisany.", "success")
                    return redirect(
                        url_for(
                            "documents.documents_to_sign",
                            submission_id=submission.submission_id,
                            token=token,
                        )
                    )
                except ValueError as exc:
                    db.rollback()
                    error = str(exc)
                    status_code = 400

        view = services.submission_training_service.public_view(db, form, submission, field, availability)
        return render_template("training_selection.html", **view, error=error, token=token,
            action_url=url_for("documents.training_selection", submission_id=submission.submission_id, token=token)), status_code


def _public_training_picker(submission_id, credential):
    if not current_app.config.get("DATABASE_URL") or not credential:
        return None
    services = get_services()
    with services.submission_repository.session_factory() as db:
        submission = db.execute(select(FormSubmission).where(FormSubmission.submission_id == submission_id)).scalar_one_or_none()
        if submission is None:
            return None
        form = db.execute(select(Form).where(Form.slug == submission.form_slug)).scalar_one_or_none()
        if form is None:
            return None
        definition = services.form_version_service.public_definition_for_submission(db, form, submission)
        if definition is None:
            return None
        field = services.submission_training_service.selection_field(form, definition)
        if field is None:
            return None
        if not services.submission_training_service.is_training_selection_unlocked(form, submission):
            return None
        availability = TrainingAvailabilityService(services.submission_repository).availability_for_field(
            form_slug=form.slug, field=field, current_submission_id=submission_id)
        view = services.submission_training_service.public_view(db, form, submission, field, availability)
        # Keep only plain view data beyond the read session.
        view["submission"] = {"submission_id": submission_id}
        return {**view, "token": credential, "error": None,
            "action_url": url_for("documents.training_selection", submission_id=submission_id, token=credential)}


@bp.get("/nextcloud-assets/<path:asset_path>")
def nextcloud_asset(asset_path: str):
    services = get_services()
    try:
        download = services.document_download_service.prepare_asset(
            storage=services.storage,
            asset_path=asset_path,
            forms_dir=current_app.config["NEXTCLOUD_FORMS_DIR"],
        )
    except Exception:
        abort(404)

    response = send_file(
        BytesIO(download.pdf_bytes),
        mimetype=download.mimetype,
        as_attachment=False,
        download_name=download.download_name,
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    if download.mimetype == "image/svg+xml":
        response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:"
    return response


@bp.post("/upload-declaration-signed/<slug>/<submission_id>")
def upload_signed_declaration(slug: str, submission_id: str):
    access = require_participant_submission_access(submission_id, slug=slug)
    require_public_csrf()
    submission = access.submission
    form_config = get_form_config(slug, submission_id) or {}
    available = get_services().document_service.available_document_files(submission)
    declaration_filename = str(submission["row"].get("declaration_filename") or "")
    if (
        not build_public_submission_status(submission["row"], form_config=form_config)["can_upload_signed_declaration"]
        or not any(file.get("filename") == declaration_filename for file in available)
    ):
        flash("Ta czynność nie jest dostępna na bieżącym etapie zgłoszenia.", "error")
        return redirect(documents_to_sign_url(submission_id, access.credential))

    try:
        result = get_services().document_signing_service.upload_signed_document(
            submission=submission,
            document_id=DocumentType.DECLARATION,
            uploaded_file=request.files.get("signed_declaration_pdf"),
        )
        if result.get("pending_review"):
            flash(result["message"], "warning")
        elif not result["is_signed"]:
            flash("Przesłany plik nie zawiera podpisu PDF.", "error")
        elif not result["is_valid"]:
            flash(_signature_error(result), "error")
        else:
            flash("Wykryto podpis elektroniczny w deklaracji.", "success")
            token = access.credential
            if token and _open_training_selection_stage(submission_id, slug):
                return redirect(
                    url_for(
                        "documents.training_selection",
                        submission_id=submission_id,
                        token=token,
                    )
                )
    except ValueError as exc:
        flash(str(exc), "error")
    except Exception as exc:
        logger.exception("Błąd uploadu podpisanej deklaracji: %s", exc)
        flash("Wystąpił błąd podczas wgrywania lub weryfikacji deklaracji.", "error")

    return redirect(documents_to_sign_url(submission_id))


@bp.route("/declaration/<slug>/<submission_id>", methods=["GET", "POST"])
def declaration_form(slug: str, submission_id: str):
    services = get_services()
    # The POST supplies the declaration fields that are still missing at this step.
    # DeclarationFlowService validates the combined stored and submitted values.
    access = require_participant_submission_access(submission_id, slug=slug, allow_incomplete=True)
    if request.method == "POST":
        require_public_csrf()
    submission = access.submission
    form_config = get_form_config(slug, submission_id)
    if not form_config:
        abort(404)
    if not build_public_submission_status(submission["row"], form_config=form_config)["can_fill_declaration"]:
        flash("Ta czynność nie jest dostępna na bieżącym etapie zgłoszenia.", "error")
        return redirect(documents_to_sign_url(submission_id, access.credential))
    if requires_additional_fields(form_config, submission["row"]):
        flash("Przed pobraniem deklaracji uzupełnij dodatkowe informacje wymagane po akceptacji wniosku.", "error")
        return redirect(documents_to_sign_url(submission_id, access.credential))

    declaration_config = get_document(form_config, DocumentType.DECLARATION)
    if not declaration_config.get("enabled"):
        flash("Deklaracja nie jest wymagana dla tego formularza.", "info")
        return redirect(documents_to_sign_url(submission_id))

    flow_result = services.declaration_flow_service.prepare_declaration_form(
        submission=submission,
        form_config=form_config,
        declaration_config=declaration_config,
        submission_repository=services.submission_repository,
    )

    if request.method == "POST":
        try:
            flow_result = services.declaration_flow_service.handle_declaration_post(
                submission_id=submission_id,
                submission=submission,
                form_config=form_config,
                declaration_config=declaration_config,
                form_data=request.form,
                rules_service=services.rules_service,
                submission_repository=services.submission_repository,
                document_service=services.document_service,
                refresh_submission=get_submission_context,
                compliance_service=services.compliance_service,
                submission_service=services.submission_service,
            )
        except Exception as exc:
            logger.exception("Nie udało się wygenerować deklaracji: %s", exc)
            flash("Nie udało się wygenerować deklaracji.", "error")
            return redirect(documents_to_sign_url(submission_id))

        if flow_result.success:
            flash(flow_result.message or "Deklaracja została wygenerowana.", "success")
            return redirect(documents_to_sign_url(submission_id))

        flash(flow_result.message or "Deklaracja zawiera błędy. Popraw wskazane pola.", "error")

    return render_template(
        "declaration_form.html",
        form_definition=flow_result.declaration_definition,
        action_url=url_for("documents.declaration_form", slug=slug, submission_id=submission_id, token=access.credential),
        errors=flow_result.errors,
        completion_url=url_for(
            "public_forms.complete_version_upgrade",
            slug=slug,
            submission_id=submission_id,
            token=access.credential,
        ) if flow_result.error_code == "incomplete_submission" and any(
            name not in {
                str(field.get("name") or "")
                for field in flow_result.declaration_definition.get("fields") or []
            }
            for name in flow_result.errors
        ) else None,
        values=values_for_rerender(
            flow_result.declaration_definition, request.form, saved_values=flow_result.values,
        ) if request.method == "POST" and flow_result.errors else flow_result.values,
    )


@bp.post("/additional-fields/<slug>/<submission_id>")
def save_additional_fields(slug: str, submission_id: str):
    services = get_services()
    access = require_participant_submission_access(submission_id, slug=slug)
    require_public_csrf()
    submission = access.submission
    form_config = get_form_config(slug, submission_id)
    if not form_config:
        abort(404)
    if not submission["can_sign_documents"] and (form_config.get("workflow") or {}).get("flow_mode") != "explicit":
        flash("Wniosek nie został jeszcze zaakceptowany przez urzędnika.", "error")
        return redirect(documents_to_sign_url(submission_id, access.credential))
    if not requires_additional_fields(form_config, submission["row"]):
        flash("Ten formularz nie wymaga dodatkowych informacji.", "info")
        return redirect(documents_to_sign_url(submission_id, access.credential))

    flow_result = services.declaration_flow_service.save_additional_fields(
        submission_id=submission_id,
        submission=submission,
        form_config=form_config,
        form_data=request.form,
        submission_repository=services.submission_repository,
        compliance_service=services.compliance_service,
        workflow_service=services.workflow_service,
        submission_service=services.submission_service,
    )
    if not flow_result.success:
        flash(flow_result.message or "Dodatkowe informacje zawierają błędy. Popraw wskazane pola.", "error")
        return render_template(
            "documents_to_sign.html",
            submission_id=submission_id,
            errors={},
            result=build_documents_to_sign_result(
                submission_id,
                submission,
                access_token=access.credential,
                additional_errors=flow_result.errors,
                additional_values=values_for_rerender(
                    flow_result.declaration_definition, request.form, saved_values=flow_result.values,
                ),
            ),
        ), 400

    flash(flow_result.message or "Dodatkowe informacje zostały zapisane. Możesz pobrać deklarację.", "success")
    return redirect(documents_to_sign_url(submission_id, access.credential))


@bp.post("/agreements/<slug>/<submission_id>/generate")
def generate_training_agreements(slug: str, submission_id: str):
    services = get_services()
    access = require_participant_submission_access(submission_id, slug=slug)
    require_public_csrf()
    submission = access.submission

    form_config = get_form_config(slug, submission_id)
    if not form_config:
        abort(404)

    try:
        result = services.agreement_flow_service.generate_training_agreements(
            submission=submission,
            form_config=form_config,
            document_service=services.document_service,
        )
        if result.success:
            _associate_generated_training_agreements(submission_id, result.agreements)
        flash(result.message or "Wygenerowano umowy.", "success" if result.success else "error")
    except Exception as exc:
        logger.exception("Nie udało się wygenerować umów szkoleniowych: %s", exc)
        flash("Nie udało się wygenerować umów szkoleniowych.", "error")

    return redirect(documents_to_sign_url(submission_id))


@bp.post("/agreements/<slug>/<submission_id>/<agreement_id>/upload")
def upload_signed_training_agreement(slug: str, submission_id: str, agreement_id: str):
    services = get_services()
    access = require_participant_submission_access(submission_id, slug=slug)
    require_public_csrf()
    submission = access.submission

    operation_token = ""
    try:
        operation_token = _claim_training_agreement_upload(submission_id, agreement_id)
        result = services.document_signing_service.upload_signed_document(
            submission=submission,
            document_id=DocumentType.TRAINING_AGREEMENT,
            uploaded_file=request.files.get("signed_agreement_pdf"),
            instance_id=agreement_id,
        )
        if result.get("pending_review"):
            flash(result["message"], "warning")
        elif not result["is_signed"]:
            flash("Przesłany plik nie zawiera podpisu PDF.", "error")
        elif not result["is_valid"]:
            flash(_signature_error(result), "error")
        else:
            marker = _lock_submission_training(
                submission_id,
                agreement_id,
                result,
                operation_token,
            )
            if marker:
                _complete_training_agreement_audit(submission_id, marker)
            flash("Podpisana umowa została wgrana. Szkolenie i miejsce zostały zablokowane.", "success")
    except AuditPendingError as exc:
        flash(str(exc), "warning")
    except ValueError as exc:
        flash(str(exc), "error")
    except Exception as exc:
        logger.exception("Błąd uploadu podpisanej umowy: %s", exc)
        flash("Wystąpił błąd podczas wgrywania lub weryfikacji umowy.", "error")
    finally:
        _release_training_agreement_upload(submission_id, operation_token)

    return redirect(documents_to_sign_url(submission_id))


@bp.post("/agreements/<slug>/<submission_id>/upload-all")
def upload_signed_training_agreements(slug: str, submission_id: str):
    """Upload multiple signed training agreements while preserving per-file results."""
    services = get_services()
    access = require_participant_submission_access(submission_id, slug=slug)
    require_public_csrf()
    submission = access.submission
    row = submission.get("row") or {}
    if str(row.get("officer_decision") or "").strip().lower() in {"nie", "rejected"}:
        return jsonify({"ok": False, "error": "Zgłoszenie nie pozwala na wgrywanie umów."}), 403
    declaration_status = str(row.get("declaration_signature_valid") or "").strip().lower()
    if declaration_status and declaration_status != "tak":
        return jsonify({"ok": False, "error": "Najpierw wgraj poprawną podpisaną deklarację."}), 403

    files = request.files.getlist("signed_agreement_files")
    if not files:
        return jsonify({"ok": False, "error": "Nie wybrano podpisanych plików PDF."}), 400

    raw_agreements = row.get("training_agreements", [])
    if isinstance(raw_agreements, str):
        try:
            raw_agreements = json.loads(raw_agreements)
        except json.JSONDecodeError:
            raw_agreements = []
    agreements = [item for item in raw_agreements if isinstance(item, dict)]
    agreements_by_filename = {}
    for agreement in agreements:
        key = _agreement_filename_key(str(agreement.get("filename") or ""))
        if key:
            agreements_by_filename.setdefault(key, []).append(agreement)
    known_ids = {
        str(item.get("id") or item.get("agreement_id") or "")
        for item in agreements
    }
    results = []
    assigned_ids = set()
    uploaded_ids = set()
    for uploaded_file in files:
        filename = Path(uploaded_file.filename or "").name
        matches = agreements_by_filename.get(_agreement_filename_key(filename), [])
        item = {"agreement_id": "", "filename": filename, "status": "unmatched", "message": ""}
        if not filename or len(matches) != 1:
            item["message"] = (
                "Nazwa pliku nie pasuje do żadnej wygenerowanej umowy."
                if not matches
                else "Nazwa pliku pasuje do więcej niż jednej umowy."
            )
            results.append(item)
            continue
        agreement = matches[0]
        agreement_id = str(agreement.get("id") or agreement.get("agreement_id") or "")
        item.update(agreement_id=agreement_id, status="rejected")
        if not agreement_id or agreement_id not in known_ids:
            item["message"] = "Nieprawidłowe przypisanie pliku do umowy."
            results.append(item)
            continue
        if agreement_id in assigned_ids:
            item["message"] = "Ta umowa została już przypisana do innego pliku."
            results.append(item)
            continue
        assigned_ids.add(agreement_id)
        normalized_status, normalized_uploaded = _training_agreement_upload_state(submission_id, agreement_id)
        if normalized_uploaded or (
            not current_app.config.get("DATABASE_URL")
            and (agreement.get("signature_valid") or str(agreement.get("signed_filename") or "").strip())
        ):
            item["message"] = "Podpisany plik dla tej umowy został już wgrany."
            results.append(item)
            continue
        participant_status = normalized_status or str(agreement.get("participant_status") or "").strip()
        if participant_status == "agreement_generated" and not agreement.get("agreement_downloaded"):
            item["message"] = "Najpierw pobierz wygenerowaną umowę."
            results.append(item)
            continue
        if participant_status and participant_status not in {
            "agreement_downloaded",
            "agreement_waiting_for_beneficiary_signature",
        }:
            item["message"] = "Ta umowa nie oczekuje na podpisany plik."
            results.append(item)
            continue
        operation_token = ""
        try:
            operation_token = _claim_training_agreement_upload(submission_id, agreement_id)
            verification = services.document_signing_service.upload_signed_document(
                submission=submission,
                document_id=DocumentType.TRAINING_AGREEMENT,
                uploaded_file=uploaded_file,
                instance_id=agreement_id,
            )
            if verification.get("pending_review"):
                item.update(status="pending_review", message=verification["message"])
            elif not verification["is_signed"]:
                item["message"] = "Plik nie zawiera podpisu PDF."
            elif not verification["is_valid"]:
                item["message"] = _signature_error(verification)
            else:
                marker = _lock_submission_training(
                    submission_id,
                    agreement_id,
                    verification,
                    operation_token,
                )
                if marker:
                    _complete_training_agreement_audit(submission_id, marker)
                item.update(status="uploaded", message="Wgrano, zweryfikowano i zablokowano szkolenie.")
                uploaded_ids.add(agreement_id)
        except AuditPendingError as exc:
            item.update(status="audit_pending", message=str(exc))
        except ValueError as exc:
            item["message"] = str(exc)
        except Exception:
            logger.exception(
                "Batch agreement upload failed public_submission_id=%s agreement_id=%s filename=%s",
                submission_id,
                agreement_id,
                filename,
            )
            item["message"] = "Wystąpił błąd podczas wgrywania lub weryfikacji."
        finally:
            _release_training_agreement_upload(submission_id, operation_token)
        results.append(item)

    uploaded_count = sum(item["status"] == "uploaded" for item in results)
    pending_agreements = [
        {
            "id": str(agreement.get("id") or agreement.get("agreement_id") or ""),
            "training_name": str(agreement.get("training_name") or ""),
            "filename": str(agreement.get("filename") or ""),
        }
        for agreement in agreements
        if str(agreement.get("filename") or "").strip()
        and not agreement.get("signature_valid")
        and not str(agreement.get("signed_filename") or "").strip()
        and str(agreement.get("id") or agreement.get("agreement_id") or "") not in uploaded_ids
    ]
    return jsonify(
        {
            "ok": uploaded_count == len(results),
            "uploaded": uploaded_count,
            "failed": len(results) - uploaded_count,
            "results": results,
            "unmatched": [item for item in results if item["status"] == "unmatched"],
            "rejected": [item for item in results if item["status"] == "rejected"],
            "pending_agreements": pending_agreements,
        }
    ), 200


@bp.post("/agreement/<slug>/<submission_id>/upload")
def upload_signed_agreement(slug: str, submission_id: str):
    access = require_participant_submission_access(submission_id, slug=slug)
    require_public_csrf()
    submission = access.submission
    try:
        result = get_services().document_signing_service.upload_signed_document(
            submission=submission,
            document_id=DocumentType.AGREEMENT,
            uploaded_file=request.files.get("signed_agreement_pdf"),
        )
        if result.get("pending_review"):
            flash(result["message"], "warning")
        elif not result["is_signed"]:
            flash("Przesłany plik nie zawiera podpisu PDF.", "error")
        elif not result["is_valid"]:
            flash(_signature_error(result), "error")
        else:
            flash("Podpisana umowa została przyjęta. Wykryto podpis elektroniczny.", "success")
    except ValueError as exc:
        flash(str(exc), "error")
    except Exception as exc:
        logger.exception("Błąd uploadu podpisanej umowy: %s", exc)
        flash("Wystąpił błąd podczas wgrywania lub weryfikacji umowy.", "error")
    return redirect(documents_to_sign_url(submission_id))


@bp.post("/upload-signed/<slug>/<submission_id>")
def upload_signed_pdf(slug: str, submission_id: str):
    access = require_participant_submission_access(submission_id, slug=slug)
    require_public_csrf()
    if not get_form_config(slug, submission_id):
        abort(404)

    services = get_services()
    try:
        upload = services.document_signing_service.upload_signed_submission_pdf(
            slug=slug,
            submission_id=submission_id,
            uploaded_file=request.files.get("signed_pdf"),
            temp_dir=current_app.config["TEMP_DIR"],
        )
        if upload.signed_filename:
            flash("Podpisany dokument został przyjęty.", "success")
        else:
            flash(PENDING_MESSAGE, "warning")
    except ValueError as exc:
        flash(str(exc), "error")
    except Exception as exc:
        logger.exception("Błąd uploadu podpisanego PDF: %s", exc)
        flash("Wystąpił błąd podczas wgrywania lub odczytu podpisu PDF.", "error")
    return redirect(url_for("documents.show_result", slug=slug, submission_id=submission_id, token=access.credential))


@bp.get("/result/<slug>/<submission_id>")
def show_result(slug: str, submission_id: str):
    services = get_services()
    access = require_participant_submission_access(submission_id, slug=slug)
    form_config = get_form_config(slug, submission_id)
    if not form_config:
        abort(404)
    submission = access.submission

    row = submission.get("row") or submission
    processing_pending = has_pending_pdf_generation(row)
    pdf_filename = "" if processing_pending else (
        row.get("pdf_filename") or services.submission_service.build_pdf_filename(slug, submission_id)
    )
    signed_pdf_filename = "" if processing_pending else (
        row.get("signed_pdf_filename") or services.submission_service.build_signed_pdf_filename(slug, submission_id)
    )

    verification = None
    signed_exists = bool(signed_pdf_filename)
    if signed_exists:
        try:
            signed_pdf_bytes = storage().get_pdf_bytes(slug, signed_pdf_filename)
            verification = verify_signed_pdf(signed_pdf_bytes)
        except Exception as exc:
            signed_exists = False
            logger.warning("Nie udało się odczytać podpisu: %s", exc)

    result = {
        "submission_id": submission_id,
        "form_slug": slug,
        "pdf_filename": pdf_filename,
        "pdf_url": "",
        "signature_request_id": "mobywatel-manual",
        "signature_status": "uploaded" if signed_exists else "manual",
        "signed_pdf_filename": signed_pdf_filename if signed_exists else "",
        "signed_pdf_url": None,
        "upload_url": "",
        "can_continue": not processing_pending,
        "processing_pending": processing_pending,
        "qualification_message": (
            "Zgłoszenie zostało zapisane. Dokument PDF oczekuje na bezpieczne ponowienie przygotowania."
            if processing_pending else ""
        ),
        # The result page is read-only and must not reflect a stored participant
        # credential into HTML, links, hidden fields or browser storage.
        "participant_credential": "",
        "form_title": form_config["title"],
        "verification": verification,
    }
    return render_template("result.html", result=result)


@bp.get("/document-steps/<slug>/<submission_id>/<step_id>/download/<filename>")
def download_document_step(slug, submission_id, step_id, filename):
    return _download_document_step(slug, submission_id, step_id, filename)


@bp.get("/document-steps/<slug>/<submission_id>/<step_id>/download/<document_id>/<filename>")
def download_document_item(slug, submission_id, step_id, document_id, filename):
    return _download_document_step(slug, submission_id, step_id, filename, document_id=document_id)


def _download_document_step(slug, submission_id, step_id, filename, *, document_id=None):
    access = require_participant_submission_access(submission_id, slug=slug)
    definition = get_form_config(slug, submission_id) or {}
    try:
        content = get_services().document_service.document_workflow.download(
            access.submission, definition, step_id, filename, document_id=document_id)
    except ValueError:
        abort(404)
    from mimetypes import guess_type
    response = send_file(BytesIO(content), mimetype=guess_type(filename)[0] or "application/octet-stream",
                         as_attachment=True, download_name=filename)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@bp.post("/document-steps/<slug>/<submission_id>/<step_id>/upload")
def upload_document_step(slug, submission_id, step_id):
    access = require_participant_submission_access(submission_id, slug=slug)
    require_public_csrf()
    definition = get_form_config(slug, submission_id) or {}
    try:
        result = get_services().document_service.document_workflow.upload(access.submission, definition, step_id,
            request.files.get("document_pdf"), instance=request.form.get("instance", ""),
            document_id=request.form.get("document_id", ""))
        flash(result.get("message") or ("Dokument został przyjęty." if result["is_valid"] else "Nie udało się zakończyć weryfikacji dokumentu."), _upload_flash_category(result))
    except ValueError as exc:
        flash(str(exc), "error")
    except Exception:
        logger.exception("Błąd obsługi etapu dokumentowego")
        flash("Nie udało się zakończyć obsługi dokumentu. Spróbuj ponownie.", "error")
    return redirect(documents_to_sign_url(submission_id, access.credential))


@bp.post("/document-steps/<slug>/<submission_id>/<step_id>/generate/<document_id>")
def generate_group_document(slug, submission_id, step_id, document_id):
    access = require_participant_submission_access(submission_id, slug=slug)
    require_public_csrf()
    definition = get_form_config(slug, submission_id) or {}
    try:
        if document_id == "declaration":
            from services.observability import trace_declaration_generation
            from services.documents.document_workflow_service import document_step_state

            row = access.submission.get("row") or access.submission
            status = document_step_state(row, step_id).get("substate") or "pending"
            with trace_declaration_generation(submission_id, step_id, status):
                get_services().document_service.document_workflow.generate_group_document(
                    access.submission, definition, step_id, document_id)
        else:
            get_services().document_service.document_workflow.generate_group_document(
                access.submission, definition, step_id, document_id)
        flash("Dokument został przygotowany.", "success")
    except ValueError as exc:
        flash(str(exc), "error")
    except Exception:
        if document_id != "declaration":
            raise
        abort(500)
    return redirect(documents_to_sign_url(submission_id, access.credential))


@bp.post("/document-steps/<slug>/<submission_id>/<step_id>/bulk-upload")
def bulk_upload_document_step(slug, submission_id, step_id):
    access = require_participant_submission_access(submission_id, slug=slug)
    require_public_csrf()
    definition = get_form_config(slug, submission_id) or {}
    from services.documents.document_workflow_service import has_document_workflow, step_documents, uses_document_group
    row = access.submission["row"]
    step = next((item for item in definition.get("workflow", {}).get("steps", [])
                 if item.get("id") == step_id and has_document_workflow(definition, item)), None)
    if not step or (row.get("workflow_step") or row.get("workflow_stage")) != step_id or not uses_document_group(definition, step):
        abort(404)
    files = request.files.getlist("document_files")
    targets = [value.split("::", 1) if "::" in value else [value, ""]
               for value in request.form.getlist("document_ids")]
    if (not files or len(files) > 20 or len(files) != len(targets) or
            len({tuple(target) for target in targets}) != len(targets)):
        abort(400)
    documents = {item["id"]: item for item in step_documents(definition, step)}
    if any(document_id not in documents for document_id, _ in targets):
        abort(404)
    # Optional files go first so completing the last required document cannot
    # advance the workflow before another selected file is processed.
    selected = sorted(zip(targets, files), key=lambda pair: bool(documents[pair[0][0]].get("required", True)))
    for (document_id, instance), uploaded in selected:
        try:
            result = get_services().document_service.document_workflow.upload(
                access.submission, definition, step_id, uploaded, document_id=document_id, instance=instance)
            flash(f"{document_id} — {uploaded.filename}: {result.get('message') or ('Przyjęto.' if result['is_valid'] else 'Odrzucono.')}",
                  _upload_flash_category(result))
        except ValueError as exc:
            flash(f"{document_id} — {uploaded.filename}: {exc}", "error")
        except Exception:
            logger.exception("Błąd zbiorczego przesyłania dokumentów")
            flash(f"{document_id} — {uploaded.filename}: nie udało się zapisać pliku.", "error")
    return redirect(documents_to_sign_url(submission_id, access.credential))


@bp.post("/version-documents/<slug>/<submission_id>/<document_id>/generate")
def generate_version_document(slug, submission_id, document_id):
    access = require_participant_submission_access(submission_id, slug=slug, allow_incomplete=True)
    require_public_csrf()
    definition = get_form_config(slug, submission_id) or {}
    try:
        markers = (((access.submission.get("row") or {}).get("data_json") or {})
                   .get("_form_version_upgrade") or {}).get("missing_documents") or []
        revision = next((item for item in markers if item.get("document_id") == document_id
                         and item.get("revision_version_id")), None)
        if revision:
            from services.form_version_service import schedule_version_sync
            with create_session_factory(current_app.config["DATABASE_URL"])() as db:
                version = db.get(FormVersion, revision["revision_version_id"])
                if not version or version.status != "published":
                    raise ValueError("Aktualna wersja dokumentu jest niedostępna.")
                schedule_version_sync(current_app._get_current_object(), version.form_id, version.id,
                                      sync_submissions=False)
            flash("Ponowiono przygotowanie dokumentu w tle.", "success")
        else:
            get_services().document_service.document_workflow.generate_version_gap(access.submission, definition, document_id)
            flash("Dokument został przygotowany.", "success")
    except ValueError as exc:
        flash(str(exc), "error")
    return redirect(documents_to_sign_url(submission_id, access.credential))


@bp.post("/version-documents/<slug>/<submission_id>/<document_id>/upload")
def upload_version_document(slug, submission_id, document_id):
    access = require_participant_submission_access(submission_id, slug=slug, allow_incomplete=True)
    require_public_csrf()
    definition = get_form_config(slug, submission_id) or {}
    try:
        result = get_services().document_service.document_workflow.upload_version_gap(
            access.submission, definition, document_id, request.files.get("document_pdf"),
            training_key=str(request.form.get("training_key") or ""))
        flash(result["message"], _upload_flash_category(result))
    except ValueError as exc:
        flash(str(exc), "error")
    return redirect(documents_to_sign_url(submission_id, access.credential))


@bp.get("/version-documents/<slug>/<submission_id>/<document_id>/download/<filename>")
def download_version_document(slug, submission_id, document_id, filename):
    access = require_participant_submission_access(submission_id, slug=slug)
    definition = get_form_config(slug, submission_id) or {}
    try:
        content = get_services().document_service.document_workflow.download_version_gap(
            access.submission, definition, document_id, filename)
    except ValueError:
        abort(404)
    response = send_file(BytesIO(content), mimetype="application/pdf", as_attachment=True, download_name=filename)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@bp.post("/document-steps/<slug>/<submission_id>/<step_id>/retry")
def retry_document_step(slug, submission_id, step_id):
    access = require_participant_submission_access(submission_id, slug=slug)
    require_public_csrf()
    definition = get_form_config(slug, submission_id) or {}
    row = access.submission["row"]
    if (row.get("workflow_step") or row.get("workflow_stage")) != step_id:
        abort(409)
    try:
        get_services().workflow_service.run_automatic_steps(row, definition)
    except ValueError as exc:
        flash(str(exc), "error")
    except Exception:
        logger.exception("Błąd przygotowania dokumentu etapu")
        flash("Nie udało się przygotować dokumentu. Spróbuj ponownie.", "error")
    return redirect(documents_to_sign_url(submission_id, access.credential))


def _render_document_fields(submission, document_step, credential, *, values=None, errors=None):
    from services.training_service import parse_training_snapshots
    definition = deepcopy(document_step["form_definition"])
    picker = _public_training_picker(submission["submission_id"], credential)
    field_values = dict(values if values is not None else document_step["values"])
    form_action_kwargs = {
        "slug": submission["form_slug"],
        "submission_id": submission["submission_id"],
        "step_id": document_step["step_id"],
        "token": credential,
    }
    if document_step.get("form_document_id"):
        form_action_kwargs["document_id"] = document_step["form_document_id"]
    form_action = url_for("documents.save_document_step_fields", **form_action_kwargs)
    for field in definition["fields"]:
        if values is None and field.get("name") in field_values.get("data_json", {}):
            field_values[field["name"]] = field_values["data_json"][field["name"]]
        if field.get("type") == "training_selection":
            if picker:
                field["catalog"] = picker["catalog"]
                field["readonly"] = not picker["selection_open"]
                if values is None:
                    field_values[field["name"]] = ",".join(item["id"] for item in picker["summary"]["items"])
            selected = parse_training_snapshots(field_values.get(field["name"]))
            if selected:
                field_values[field["name"]] = ",".join(item["id"] for item in selected)
    return render_template("form_page.html", form_definition=definition, slug=submission["form_slug"],
        form_action=form_action, document_mode=True, document_status=document_step["status"], document_instruction=document_step.get("instruction") or {},
        document_back_url=documents_to_sign_url(submission["submission_id"], credential),
        values=field_values, errors=errors or {}, form_error="Popraw wskazane pola." if errors else "")


@bp.get("/document-steps/<slug>/<submission_id>/<step_id>/fields")
def document_step_fields(slug, submission_id, step_id):
    access = require_participant_submission_access(
        submission_id, slug=slug
    )
    definition = get_form_config(slug, submission_id) or {}
    row = access.submission["row"]

    current_step = (
        row.get("workflow_step")
        or row.get("workflow_stage")
    )

    if current_step != step_id:
        abort(404)

    service = get_services().document_service.document_workflow
    view = service.view(row, definition)

    if (
        not view
        or view.get("step_id") != step_id
        or not view.get("form_definition")
    ):
        abort(404)

    document_id = str(
        request.args.get("document_id") or ""
    ).strip()

    if (
        document_id
        and document_id != view.get("form_document_id")
    ):
        abort(404)

    return _render_document_fields(
        access.submission,
        view,
        access.credential,
    )

@bp.post("/document-steps/<slug>/<submission_id>/<step_id>/fields")
def save_document_step_fields(slug, submission_id, step_id):
    access = require_participant_submission_access(
        submission_id,
        slug=slug,
    )
    require_public_csrf()
    definition = get_form_config(slug, submission_id) or {}
    service = get_services().document_service.document_workflow
    document_id = str(
            request.args.get("document_id") or ""
        ).strip() or None
    try:
        _, _, selected_document = service._current(
            access.submission, definition, step_id, document_id=document_id)
    except ValueError:
        abort(404)
    if selected_document is None:
        abort(404)
    try:
        result = service.save_fields(
                access.submission,
                definition,
                step_id,
                request.form,
                document_id=document_id,
                generate=request.form.get("document_action") != "save",
            )
        if not result.success:
            view = service.view(access.submission["row"], definition)
            view["form_definition"] = result.declaration_definition
            view["form_document_id"] = document_id or view.get("form_document_id")
            field_values = values_for_rerender(result.declaration_definition, request.form, saved_values=result.values)
            return _render_document_fields(access.submission, view, access.credential, values=field_values, errors=result.errors), 400
        flash("Dane dokumentu zostały zapisane.", "success")
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(documents_to_sign_url(submission_id, access.credential)), 303
    except Exception:
        logger.exception("Nie udało się przygotować dokumentu po zapisie pól")
        flash("Nie udało się przygotować dokumentu. Sprawdź zapisane dane i spróbuj ponownie.", "error")
    return redirect(documents_to_sign_url(submission_id, access.credential))


def build_documents_to_sign_result(
    submission_id: str,
    submission: dict,
    access_token: str = "",
    additional_errors: dict | None = None,
    additional_values: dict | None = None,
) -> dict:
    services = get_services()
    form_config = get_form_config(submission["form_slug"], submission_id) or {}
    declaration_config = services.document_service.get_document_by_id(form_config, DocumentType.DECLARATION) or {}
    declaration_label = declaration_config.get("participant_label") or declaration_config.get("label") or "Deklaracja"
    training_picker = _public_training_picker(submission_id, access_token)
    agreement_stages = {}
    session_factory = getattr(services.submission_repository, "session_factory", None)
    if session_factory:
        with session_factory() as db:
            agreement_stages = services.submission_training_service.agreement_stages_for_submission(
                db, submission_id)
    row = submission["row"]
    document_step = services.document_service.document_workflow.view(row, form_config)
    completed_document_files = services.document_service.document_workflow.completed_files(row, form_config)
    if document_step:
        return {"document_step": document_step, "status": document_step["status"], "submission_id": submission_id,
                "form_title": submission["form_title"], "form_slug": submission["form_slug"], "access_token": access_token,
                "completed_document_files": completed_document_files, "training_picker": training_picker,
                "agreement_stages": agreement_stages,
                "agreement_stages_authoritative": bool(session_factory)}
    if requires_additional_fields(form_config, row):
        result = services.document_service.document_view_service.build_additional_fields_result(
            submission_id=submission_id,
            submission=submission,
            form_config=form_config,
            additional_definition=build_additional_fields_definition(form_config, row),
            additional_action_url=url_for(
                "documents.save_additional_fields",
                slug=submission["form_slug"],
                submission_id=submission_id,
            ),
            status_labeler=workflow_status_label,
            additional_errors=additional_errors,
            additional_values=additional_values,
        )
        result["access_token"] = access_token
        result["training_picker"] = training_picker
        result["declaration_label"] = declaration_label
        result["declaration_enabled"] = bool(declaration_config.get("enabled"))
        return result

    declaration = build_existing_declaration_result(services, submission, form_config)

    refreshed_submission = get_submission_context(submission_id) or submission
    _enrich_training_agreement_states(refreshed_submission)
    row = refreshed_submission["row"]
    process_state = build_process_state(row)
    current_step = services.workflow_service.get_current_step(row, form_config)
    available_actions = services.workflow_service.get_available_actions(row, form_config)
    documents_view = services.document_service.build_documents_view(
        refreshed_submission, form_config, available_actions,
        access_token=access_token)  # SEC-021: reuse the credential, a page view must not mint one
    configured_agreement = services.document_service.get_document_by_id(form_config, DocumentType.AGREEMENT)
    configured_training_agreement = services.document_service.get_document_by_id(
        form_config, DocumentType.TRAINING_AGREEMENT
    )
    agreement_document = (
        configured_agreement
        if configured_agreement and str(configured_agreement.get("template_html") or "").strip()
        else configured_training_agreement
        if configured_training_agreement and configured_training_agreement.get("enabled", True)
        else configured_agreement
    )
    agreement_required = bool(agreement_document and agreement_document.get("enabled", True))
    agreement_template_configured = bool(
        agreement_required
        and str(agreement_document.get("template_html") or agreement_document.get("template") or "").strip()
    )

    result = services.document_service.document_view_service.build_documents_to_sign_result(
        submission_id=submission_id,
        submission=refreshed_submission,
        form_config=form_config,
        declaration=declaration,
        process_state=process_state,
        current_step=current_step,
        available_actions=available_actions,
        documents_view=documents_view,
        download_url_builder=lambda filename, signed=False: services.document_service.build_download_url(
            refreshed_submission,
            filename,
            signed=signed,
            access_token=access_token,
        ),
        office_download_url_builder=lambda training_key: url_for(
            "documents.download_office_signed_agreement",
            slug=refreshed_submission["form_slug"], submission_id=submission_id,
            training_key=training_key, token=access_token,
        ),
        declaration_upload_url=url_for(
            "documents.upload_signed_declaration",
            slug=refreshed_submission["form_slug"],
            submission_id=submission_id,
        ),
        generate_agreement_url=url_for(
            "documents.generate_training_agreements",
            slug=refreshed_submission["form_slug"],
            submission_id=submission_id,
        ),
        agreement_upload_url_builder=lambda agreement_id: url_for(
            "documents.upload_signed_training_agreement",
            slug=refreshed_submission["form_slug"],
            submission_id=submission_id,
            agreement_id=agreement_id,
        ),
        agreement_upload_url=url_for(
            "documents.upload_signed_agreement",
            slug=refreshed_submission["form_slug"],
            submission_id=submission_id,
        ),
        agreement_required=agreement_required,
        agreement_template_configured=agreement_template_configured,
        status_labeler=workflow_status_label,
        available_filenames=documents_view.get("available_filenames", set()),
    )
    result["agreement_stages"] = agreement_stages
    result["agreement_stages_authoritative"] = bool(session_factory)
    result["access_token"] = access_token
    result["training_picker"] = training_picker
    result["declaration_label"] = declaration_label
    result["declaration_enabled"] = bool(declaration_config.get("enabled"))
    result["completed_document_files"] = completed_document_files
    result["form_slug"] = submission["form_slug"]
    training_field = get_training_selection_field(form_config)
    result["training_selection_url"] = (
        url_for(
            "documents.training_selection",
            submission_id=submission_id,
            token=access_token,
        )
        if training_picker and training_picker.get("selection_open")
        and access_token and training_field and training_field.get("enabled", True)
        else ""
    )
    return result


def build_existing_declaration_result(services, submission: dict, form_config: dict) -> dict:
    declaration_config = services.document_service.get_document_by_id(form_config, DocumentType.DECLARATION)
    if not declaration_config or not declaration_config.get("enabled", True):
        return {"enabled": False, "filename": "", "created": False, "document_id": DocumentType.DECLARATION}

    row = submission["row"]
    filename = str(row.get("declaration_filename") or "").strip()
    generated = str(row.get("declaration_generated") or "").strip().lower() == "tak"
    return {
        "enabled": True,
        "filename": filename if generated else "",
        "created": False,
        "document_id": DocumentType.DECLARATION,
        "document": declaration_config,
    }


def _version_gap_view(submission, submission_id):
    marker = (((submission.get("row") or {}).get("data_json") or {}).get("_form_version_upgrade") or {})
    pending = marker.get("missing_documents") or []
    if not pending:
        return []
    definition = get_form_config(submission["form_slug"], submission_id) or {}
    files = get_services().submission_document_service.list_documents(submission_id)
    from services.training_service import parse_training_snapshots
    training_names = {item["id"]: item["name"] for item in parse_training_snapshots(
        (submission.get("row") or {}).get("selected_trainings"))}
    view = []
    for item in pending:
        document = get_services().document_service.get_document_by_id(definition, item.get("document_id"))
        if not document or not document.get("enabled", True):
            continue
        generated = max((file for file in files if file.get("document_id") == item["document_id"]
                         and file.get("workflow_step_at_upload") == item["step_id"]
                         and int(file.get("id") or 0) > int(item.get("minimum_file_id") or 0)
                         and str(file.get("training_key") or "") == str(item.get("training_key") or "")
                         and file.get("status") == "generated"),
                        key=lambda file: int(file.get("id") or 0), default=None)
        view.append({**item, "label": document.get("participant_label") or document.get("label") or item.get("label"),
                     "training_name": training_names.get(str(item.get("training_key") or ""), ""),
                     "generated_filename": generated["filename"] if generated else ""})
    return view


def _with_participant_document_list(submission_id, result, version_gaps):
    if result:
        services = get_services()
        view_service = services.document_service.document_view_service
        result["document_list"] = view_service.build_participant_document_list(
            result, version_gaps, services.submission_document_service.list_documents(submission_id))
        result["display_status"] = view_service.participant_display_status(result, result["document_list"])
    return result


@bp.route("/do-podpisania", methods=["GET", "POST"])
def documents_to_sign():
    if request.method == "GET":
        submission_id = request.args.get("submission_id", "").strip()
        access_token = participant_credential()
        if submission_id:
            access = resolve_participant_submission_access(submission_id)
            if access is None:
                return render_template(
                    "documents_to_sign.html", submission_id="",
                    errors={}, result=None, access_token="", access_denied=True,
                ), 404
            submission = access.submission
            access_token = access.credential
            errors = {}
            result = None
            status_code = 200
            upgrade_state = (
                ((submission.get("row") or {}).get("data_json") or {})
                .get("_form_version_upgrade") or {}
            )

            needs_upgrade_data = bool(
                upgrade_state.get("missing_fields")
            )

            if needs_upgrade_data:
                pass  # Show the completion action before any document preparation.
            elif not submission["can_sign_documents"] and not submission.get("can_view_status_details"):
                errors["submission_id"] = "Wniosek nie został jeszcze zaakceptowany przez urzędnika."
                status_code = 400
            else:
                try:
                    result = build_documents_to_sign_result(submission_id, submission, access_token=access_token)
                except Exception as exc:
                    logger.exception("Nie udało się przygotować dokumentów do podpisania: %s", exc)
                    errors["submission_id"] = "Nie udało się przygotować dokumentów do podpisania."
                    status_code = 500

            if result and result.get("document_step", {}).get("form_definition"):
                return _render_document_fields(submission, result["document_step"], access_token), status_code
            version_gaps = _version_gap_view(submission, submission_id)
            result = _with_participant_document_list(submission_id, result, version_gaps)
            return render_template(
                "documents_to_sign.html",
                submission_id=submission_id,
                errors=errors,
                result=result,
                access_token=access_token,
                submission=submission,
            ), status_code

        return render_template(
            "documents_to_sign.html",
            submission_id="",
            errors={},
            result=None,
            access_token="",
        )

    submission_id = request.form.get("submission_id", "").strip()
    access_token = participant_credential()
    errors = {}
    submission = None

    if not submission_id:
        errors["submission_id"] = "Podaj ID wniosku."
    else:
        access = require_participant_submission_access(submission_id)
        submission = access.submission
        access_token = access.credential
        require_public_csrf()
        if not submission["can_sign_documents"] and not submission.get("can_view_status_details"):
            errors["submission_id"] = "Wniosek nie został jeszcze zaakceptowany przez urzędnika."
    if errors:
        return render_template(
            "documents_to_sign.html",
            submission_id=submission_id,
            errors=errors,
            result=None,
            access_token=access_token,
        ), 400

    try:
        result = build_documents_to_sign_result(submission_id, submission, access_token=access_token)
    except Exception as exc:
        logger.exception("Nie udało się przygotować dokumentów do podpisania: %s", exc)
        errors["submission_id"] = "Nie udało się przygotować dokumentów do podpisania."
        return render_template(
            "documents_to_sign.html",
            submission_id=submission_id,
            errors=errors,
            result=None,
            access_token=access_token,
        ), 500

    if result and result.get("document_step", {}).get("form_definition"):
        return _render_document_fields(submission, result["document_step"], access_token)
    version_gaps = _version_gap_view(submission, submission_id)
    result = _with_participant_document_list(submission_id, result, version_gaps)
    return render_template(
        "documents_to_sign.html",
        submission_id=submission_id,
        errors={},
        result=result,
        access_token=access_token,
        submission=submission,
    )

@bp.get("/downloads/pdfs/<slug>/<path:filename>")
def download_pdf(slug: str, filename: str):
    services = get_services()
    try:
        clean_filename = services.document_download_service.clean_pdf_filename(filename)
        submission = services.submission_repository.find_by_pdf(slug, clean_filename)
        if not submission:
            abort(404)
        require_participant_submission_access(
            str(submission.get("submission_id") or ""),
            slug=slug,
            submission=submission,
        )
        services.submission_document_service.backfill_existing_legacy_documents(submission)
        metadata = services.submission_repository.get_file_metadata(
            submission.get("submission_id", ""), clean_filename, signed=None
        )
        allowed_types = {
            "",
            SubmissionDocumentType.FORM_PDF,
            SubmissionDocumentType.DECLARATION,
            SubmissionDocumentType.AGREEMENT,
            SubmissionDocumentType.TRAINING_AGREEMENT,
            SubmissionDocumentType.SIGNED_AGREEMENT,
            SubmissionDocumentType.SIGNED_TRAINING_AGREEMENT,
            "agreement_signed_by_office",
        }
        if metadata and str(metadata.get("document_type") or "") not in allowed_types:
            abort(404)
        form_config = get_form_config(slug, str(submission.get("submission_id") or "")) or {}
        if clean_filename == str(submission.get("declaration_filename") or "") and requires_additional_fields(form_config, submission):
            flash("Przed pobraniem deklaracji uzupełnij dodatkowe informacje wymagane po akceptacji wniosku.", "error")
            abort(403)
        download = services.document_download_service.prepare_download(
            document_service=services.document_service,
            submission=submission,
            filename=clean_filename,
            signed=bool((metadata or {}).get("signed", False)),
        )
        logger.info(
            "Document download public_submission_id=%s internal_submission_id=%s filename=%s "
            "document_type=%s storage_path=%s file_found=%s.",
            submission.get("submission_id", ""),
            submission.get("id", ""),
            clean_filename,
            (metadata or {}).get("document_type", "legacy"),
            (metadata or {}).get("storage_path", ""),
            True,
        )
        try:
            services.audit_log_service.log_event(
                "DOCUMENT_DOWNLOADED",
                submission.get("submission_id", ""),
                slug,
                metadata={"filename": clean_filename, "signed": bool((metadata or {}).get("signed", False))},
            )
        except Exception as exc:
            logger.error(
                "document_download_audit_failed submission_id=%s error_type=%s",
                submission.get("submission_id", ""),
                type(exc).__name__,
            )
            abort(503, description="Nie można teraz zarejestrować pobrania dokumentu.")
        raw_training_agreements = submission.get("training_agreements")
        if isinstance(raw_training_agreements, str):
            try:
                raw_training_agreements = json.loads(raw_training_agreements)
            except json.JSONDecodeError:
                raw_training_agreements = []
        matching_training_agreement = next(
            (
                item for item in (raw_training_agreements or [])
                if isinstance(item, dict) and str(item.get("filename") or "") == clean_filename
            ),
            None,
        )
        if (
            str((metadata or {}).get("document_type") or "") == SubmissionDocumentType.TRAINING_AGREEMENT
            or matching_training_agreement is not None
        ):
            agreement_key = str(
                (metadata or {}).get("training_key")
                or (matching_training_agreement or {}).get("id")
                or (matching_training_agreement or {}).get("training_id")
                or ""
            )
            if _mark_training_agreement_downloaded(
                str(submission.get("submission_id") or ""),
                agreement_key,
                clean_filename,
            ):
                try:
                    services.audit_log_service.log_event(
                        "agreement_downloaded_by_beneficiary",
                        submission.get("submission_id", ""),
                        slug,
                        metadata={
                            "filename": clean_filename,
                            "training_key": agreement_key,
                        },
                    )
                except Exception as exc:
                    logger.error(
                        "agreement_download_audit_failed submission_id=%s error_type=%s",
                        submission.get("submission_id", ""),
                        type(exc).__name__,
                    )
                    abort(503, description="Nie można teraz zarejestrować pobrania umowy.")
    except HTTPException:
        raise
    except (FileNotFoundError, ValueError):
        logger.warning(
            "Document download failed slug=%s filename=%s.",
            slug,
            Path(filename).name,
            exc_info=True,
        )
        abort(404)
    except Exception as exc:
        logger.error(
            "document_download_dependency_failed slug=%s filename=%s error_type=%s",
            slug,
            Path(filename).name,
            type(exc).__name__,
        )
        abort(503, description="Dokument jest chwilowo niedostępny.")
    
    download_name = download.download_name

    training = matching_training_agreement or {}
    is_training_agreement = (
        matching_training_agreement is not None
        or (metadata or {}).get("document_type")
        == SubmissionDocumentType.TRAINING_AGREEMENT
    )

    if is_training_agreement:
        training_id = str(
            (metadata or {}).get("training_key")
            or training.get("training_id")
            or training.get("id")
            or ""
        ).strip()

        document_id = str(
            (metadata or {}).get("document_id") or ""
        ).strip()

        document = next(
            (
                item for item in form_config.get("documents", [])
                if item.get("id") == document_id
                and item.get("filename_pattern")
            ),
            None,
        )

        if document is None:
            document = next(
                (
                    item for item in form_config.get("documents", [])
                    if item.get("id") in {"agreement", "training_agreement"}
                    and item.get("filename_pattern")
                ),
                None,
            )

        if document and training_id:
            row = submission.get("row") or submission
            stored_data = row.get("data_json") or {}

            if isinstance(stored_data, str):
                try:
                    stored_data = json.loads(stored_data)
                except (json.JSONDecodeError, TypeError):
                    stored_data = {}

            if not isinstance(stored_data, dict):
                stored_data = {}

            naming_values = {
                **row,
                **stored_data,
                "training_id": training_id,
                "training_name": training.get("training_name", ""),
                "agreement_sequence": training.get("sequence", 1),
            }

            download_name = (
                services.document_service.build_filename_for_document(
                    document,
                    naming_values,
                    document["id"],
                )
            )

    return send_file(
        BytesIO(download.pdf_bytes),
        mimetype=download.mimetype,
        as_attachment=True,
        download_name=download_name,
    )


@bp.get("/downloads/office/<slug>/<submission_id>/<training_key>")
def download_office_signed_agreement(slug: str, submission_id: str, training_key: str):
    require_participant_submission_access(submission_id, slug=slug)
    services = get_services()
    database_url = current_app.config.get("DATABASE_URL")
    if not database_url:
        abort(404)
    with create_session_factory(database_url)() as db:
        submission = db.execute(select(FormSubmission).where(
            FormSubmission.submission_id == submission_id,
            FormSubmission.form_slug == slug,
            FormSubmission.deleted_at.is_(None),
        )).scalar_one_or_none()
        if submission is None:
            abort(404)
        training = db.execute(select(SubmissionTraining).where(
            SubmissionTraining.submission_id == submission.id,
            SubmissionTraining.training_id == training_key,
            SubmissionTraining.status == "agreement_signed_by_office",
        )).scalar_one_or_none()
        if training is None:
            abort(404)
        key = str(training.agreement_id or training.training_id)
        final = db.execute(select(SubmissionFile).where(
            SubmissionFile.submission_id == submission.id,
            SubmissionFile.public_submission_id == submission_id,
            SubmissionFile.form_slug == slug,
            SubmissionFile.document_type == "agreement_signed_by_office",
            SubmissionFile.training_key == key,
            SubmissionFile.status == "signed",
            SubmissionFile.signed.is_(True),
        ).order_by(SubmissionFile.id.desc())).scalars().first()
        verification = dict(final.signature_validation_result or {}) if final is not None else {}
        if final is None or verification.get("assignment_status") != "EXACT_FILENAME_MATCH":
            abort(404)
        try:
            content = services.document_service.document_storage_service.read_document_bytes(
                storage=services.document_service.storage, slug=slug,
                filename=final.filename, metadata={"storage_path": final.storage_path},
                submission_id=submission_id, strict_metadata=True)
            if final.size_bytes != len(content) or sha256(content).hexdigest() != final.checksum_sha256:
                abort(503)
            services.audit_log_service.log_event(
                "DOCUMENT_DOWNLOADED", submission_id, slug,
                actor="participant", metadata={"file_id": final.id, "training_id": training_key,
                                                "document_type": "agreement_signed_by_office"})
        except HTTPException:
            raise
        except Exception:
            logger.exception("office_signed_agreement_download_failed submission_id=%s training_key=%s", submission_id, training_key)
            abort(503)
        return send_file(BytesIO(content), mimetype="application/pdf", as_attachment=True,
                         download_name=final.filename)


@bp.get("/downloads/signed/<slug>/<path:filename>")
def download_signed_pdf(slug: str, filename: str):
    services = get_services()
    try:
        clean_filename = services.document_download_service.clean_pdf_filename(filename)
        submission = services.submission_repository.find_by_pdf(slug, clean_filename)
        if not submission:
            abort(404)
        require_participant_submission_access(
            str(submission.get("submission_id") or ""),
            slug=slug,
            submission=submission,
        )
        services.submission_document_service.backfill_existing_legacy_documents(submission)
        metadata = services.submission_repository.get_file_metadata(
            submission.get("submission_id", ""), clean_filename, signed=True
        )
        allowed_types = {
            "",
            SubmissionDocumentType.SIGNED_FORM_PDF,
            SubmissionDocumentType.SIGNED_DECLARATION,
            SubmissionDocumentType.SIGNED_AGREEMENT,
            SubmissionDocumentType.SIGNED_TRAINING_AGREEMENT,
        }
        if metadata and str(metadata.get("document_type") or "") not in allowed_types:
            abort(404)
        download = services.document_download_service.prepare_download(
            document_service=services.document_service,
            submission=submission,
            filename=clean_filename,
            signed=True,
        )
        logger.info(
            "Signed document download public_submission_id=%s internal_submission_id=%s filename=%s "
            "document_type=%s storage_path=%s file_found=%s.",
            submission.get("submission_id", ""),
            submission.get("id", ""),
            clean_filename,
            (metadata or {}).get("document_type", "legacy"),
            (metadata or {}).get("storage_path", ""),
            True,
        )
        try:
            services.audit_log_service.log_event(
                "DOCUMENT_DOWNLOADED",
                submission.get("submission_id", ""),
                slug,
                metadata={"filename": clean_filename, "signed": True},
            )
        except Exception as exc:
            logger.error(
                "signed_document_download_audit_failed submission_id=%s error_type=%s",
                submission.get("submission_id", ""),
                type(exc).__name__,
            )
            abort(503, description="Nie można teraz zarejestrować pobrania dokumentu.")
        return send_file(
            BytesIO(download.pdf_bytes),
            mimetype=download.mimetype,
            as_attachment=True,
            download_name=download.download_name,
        )
    except HTTPException:
        raise
    except (FileNotFoundError, ValueError):
        logger.warning(
            "Signed document download failed slug=%s filename=%s.",
            slug,
            Path(filename).name,
            exc_info=True,
        )
        abort(404)
    except Exception as exc:
        logger.error(
            "signed_document_download_dependency_failed slug=%s filename=%s error_type=%s",
            slug,
            Path(filename).name,
            type(exc).__name__,
        )
        abort(503, description="Dokument jest chwilowo niedostępny.")
