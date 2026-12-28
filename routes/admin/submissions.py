from __future__ import annotations

import csv
from io import BytesIO
from io import StringIO
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from traceback import extract_tb

from flask import abort, current_app, flash, g, make_response, redirect, render_template, request, send_file, url_for
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from models import (
    EmailLog,
    Form,
    FormField,
    FormRegulationVersion,
    FormSubmission,
    FormVersion, 
    MailFooter,
    MailTemplate,
    SubmissionDecision,
    RepeatableGroupItemDecision,
    SubmissionChecklistEvidence,
    SubmissionChecklistItemResult,
    SubmissionInternalNote,
    SubmissionStepDeadline,
    SubmissionAssignmentHistory,
    SubmissionFile,
    SubmissionWorkflowEvent,
    User,
    VerificationChecklistItemDefinition,
)
from services.submission_training_service import TrainingSelectionError, lock_form_seats
from services.verification_checklist_service import (
    VerificationChecklistError,
    VerificationChecklistPermissionError,
)
from services.submission_internal_note_service import (
    SubmissionInternalNoteError,
    SubmissionInternalNotePermissionError,
)
from services.decision_definition_service import DecisionDefinitionError
from form_loader import has_additional_fields_after_acceptance, values_for_rerender
from services.admin_workflow_view_service import build_admin_workflow_view
from services.beneficiary_agreement_service import (
    AGREEMENT_DECISION_ROLES,
    BeneficiaryAgreementDecisionError,
    can_edit_application_decision,
)
from services.blocked_agreement_admin_service import BlockedAgreementActionError
from services.admin_submission_service import (
    BUILTIN_SENSITIVE_FIELDS,
    admin_status_label,
    build_status_filter_options,
    build_submission_detail_sections,
    build_filter_fields,
    build_training_filter_options,
    filter_submissions,
    filter_submissions_by_training,
    paginate_submissions,
    format_submission_value,
    sort_submissions,
    submission_decision_label,
    submission_status_label,
    submission_step_label,
    submission_value,
    editable_submission_definition,
    submission_answer_values,
    submission_edit_block_reason,
    update_submission_answers,
)
from services.workflow_service import WorkflowTransitionError, current_workflow_step
from services.access_token_service import participant_link_token
from services.process_service import ProcessStatus, has_pending_pdf_generation
from services.audit_log_service import AuditPendingError, pending_audit_state
from services.submission_permanent_delete_service import SubmissionPermanentDeleteError
from services.process_instruction_service import build_process_instruction_view
from services.office_signed_agreement_service import OfficeSignedAgreementError
from services.csv_safety import csv_safe as _csv_safe
from services.signature_review_service import SignatureReviewService, is_pending
from services.training_agreement_service import get_training_selection_field
from services.training_availability_service import TrainingAvailabilityService
from services.training_service import format_price_pln
from services.submission_stage_rollback_service import ALLOWED_ROLES, StageRollbackError
from services.submission_correction_service import SubmissionCorrectionError
from services.submission_assignment_service import (
    PRIORITIES,
    PRIORITY_LABELS,
    SubmissionAssignmentError,
    SubmissionAssignmentPermissionError,
)
from statuses import WAITING_FOR_CORRECTION

from . import (
    OFFICER_DECISIONS,
    ROLE_ADMIN,
    ROLE_SUPER_ADMIN,
    active_fields_for_form,
    bp,
    can_manage_form,
    db_session_factory,
    ensure_form_access,
    has_permission,
    list_accessible_forms,
    login_required,
    role_required,
    parse_int,
)
from .auth import safe_local_redirect_target


def _safe_next_target() -> str | None:
    """Tylko lokalne ścieżki jako cel przekierowania (CWE-601)."""
    return safe_local_redirect_target(request.form.get("next"))


def _pagination_urls(endpoint: str, pagination: dict, **route_values) -> dict[str, str]:
    values = request.args.to_dict(flat=True)
    result = {"previous": "", "next": ""}
    if pagination["has_previous"]:
        result["previous"] = url_for(endpoint, **route_values, **{**values, "page": pagination["page"] - 1})
    if pagination["has_next"]:
        result["next"] = url_for(endpoint, **route_values, **{**values, "page": pagination["page"] + 1})
    return result


def _require_email_permission(db, form: Form, requested: bool) -> None:
    if requested and not has_permission(db, "can_send_email", form=form):
        abort(403)


def _submission_sort_urls(endpoint: str, **route_values) -> dict[str, str]:
    current_sort = request.args.get("sort") or "created_at"
    current_direction = request.args.get("direction") if request.args.get("direction") in {"asc", "desc"} else "desc"
    result = {}
    for field in ("submission_id", "full_name", "email", "telefon", "created_at", "form_slug", "process_status", "workflow_stage"):
        values = request.args.to_dict(flat=True)
        values.pop("page", None)
        values["sort"] = field
        values["direction"] = "desc" if current_sort == field and current_direction == "asc" else "asc"
        result[field] = url_for(endpoint, **route_values, **values)
    return result


def _get_primary_agreement_number(submission) -> str:
    agreements = getattr(submission, "training_agreements", None) or []

    if isinstance(agreements, dict):
        agreements = agreements.get("agreements", [])

    if not isinstance(agreements, list):
        return ""

    for agreement in agreements:
        if not isinstance(agreement, dict):
            continue

        number = (
            agreement.get("agreement_number")
            or agreement.get("number")
            or agreement.get("agreementNo")
            or ""
        )

        if number:
            return str(number)

    return ""


def _parse_due_at(value: str) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise SubmissionAssignmentError("Nieprawidłowy termin sprawy.") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(current_app.config.get("APP_TIMEZONE", "Europe/Warsaw")))
    return parsed.astimezone(timezone.utc)


@bp.post("/forms/<int:form_id>/submissions/recheck-qualification")
@login_required
def submissions_recheck_qualification(form_id: int):
    services = current_app.extensions["services"]

    summary = {
        "checked": 0,
        "passed": 0,
        "resumed": 0,
        "auto_rejected": 0,
        "officer_decision": 0,
        "errors": 0,
    }
    errors = []

    with db_session_factory()() as db:
        form = ensure_form_access(
            db,
            form_id,
            permission="can_make_decision",
        )

        public_ids = list(
            dict.fromkeys(
                value.strip()
                for value in request.form.getlist("submission_ids")
                if value.strip()
            )
        )

        if not public_ids:
            flash(
                "Nie zaznaczono żadnego zgłoszenia.",
                "warning",
            )
            return redirect(
                _safe_next_target()
                or url_for(
                    "admin.submissions_list",
                    form_id=form_id,
                )
            )

        submissions = (
            db.execute(
                select(FormSubmission).where(
                    FormSubmission.form_slug == form.slug,
                    FormSubmission.submission_id.in_(public_ids),
                )
            )
            .scalars()
            .all()
        )

        found_ids = {
            submission.submission_id
            for submission in submissions
        }

        invalid_ids = set(public_ids) - found_ids

        if invalid_ids:
            abort(403)
        for submission in submissions:
            try:
                version = services.form_version_service.resolve_for_submission(db, submission)
                if submission.form_version_id and version is None:
                    raise LookupError("Brak wersji formularza przypisanej do zgłoszenia.")
                form_config = services.form_config_service.normalize_form_config(
                    (version.definition_json if version else form.definition_json) or {}
                )
                result = (
                    services.submission_service.reevaluate_qualification(
                        submission.submission_id,
                        form_config,
                        actor_user_id=g.admin_user.id,
                    )
                )

                summary["checked"] += 1

                outcome = result["outcome"]

                if outcome == "passed":
                    summary["passed"] += 1
                    if result.get("resumed"):
                        summary["resumed"] += 1
                elif outcome == "auto_rejected":
                    summary["auto_rejected"] += 1
                elif outcome == "officer_decision":
                    summary["officer_decision"] += 1

            except Exception as exc:
                current_app.logger.exception(
                    "qualification_recheck_failed submission_id=%s",
                    submission.submission_id,
                )

                summary["errors"] += 1
                errors.append(
                    f"{submission.submission_id}: {exc}"
                )

    flash(
        (
            f"Ponownie sprawdzono: {summary['checked']}; "
            f"spełnia warunki: {summary['passed']}; "
            f"wznowiono proces: {summary['resumed']}; "
            f"odrzucone automatycznie: "
            f"{summary['auto_rejected']}; "
            f"wymaga decyzji: "
            f"{summary['officer_decision']}; "
            f"błędy: {summary['errors']}."
        ),
        (
            "success"
            if summary["errors"] == 0
            else "warning"
        ),
    )

    for error in errors[:10]:
        flash(error, "warning")

    return redirect(
        _safe_next_target()
        or url_for(
            "admin.submissions_list",
            form_id=form_id,
        )
    )


@bp.get("/submissions")
@login_required
def submissions_all():
    user = g.admin_user
    with db_session_factory()() as db:
        permission_service = current_app.extensions["services"].permission_service
        view_form_ids = permission_service.form_ids_with_permission(
            db, user, "can_view_submissions"
        )
        forms = list(db.execute(
            select(Form)
            .where(Form.id.in_(view_form_ids or [-1]))
            .order_by(Form.sort_order, Form.name)
        ).scalars())
        form_by_slug = {form.slug: form for form in forms}
        slugs = list(form_by_slug.keys())
        if user.role != ROLE_SUPER_ADMIN and not slugs:
            submissions = []
        else:
            query = select(FormSubmission).where(FormSubmission.deleted_at.is_(None))
            if user.role != ROLE_SUPER_ADMIN:
                query = query.where(FormSubmission.form_slug.in_(slugs))
            query = current_app.extensions["services"].submission_assignment_service.apply_filters(
                query, request.args, current_user_id=user.id
            )
            submissions = db.execute(query).scalars().all()
        requested_form_id = str(request.args.get("form_id") or "").strip()
        selected_form = next((form for form in forms if str(form.id) == requested_form_id), None)
        filter_args = request.args.to_dict(flat=True)
        if requested_form_id:
            filter_args["form_slug"] = selected_form.slug if selected_form else "__invalid_form__"
        submissions = filter_submissions(
            submissions,
            filter_args,
            timezone_name=current_app.config.get("APP_TIMEZONE", "Europe/Warsaw"),
        )
        checklist_status = str(request.args.get("checklist_status") or "").strip()
        if checklist_status in {"incomplete", "blocking_failure", "ready"}:
            checklist_service = current_app.extensions["services"].verification_checklist_service
            submissions = [
                item for item in submissions
                if checklist_service.status_for_submission(db, item) == checklist_status
            ]
        submissions = sort_submissions(
            submissions,
            request.args.get("sort") or "created_at",
            request.args.get("direction") or "desc",
        )
        status_options = build_status_filter_options(forms, submissions)
        submissions, pagination = paginate_submissions(
            submissions, request.args.get("page"), request.args.get("per_page")
        )
        pagination_urls = _pagination_urls("admin.submissions_all", pagination)
        sort_urls = _submission_sort_urls("admin.submissions_all")
        assignment_service = current_app.extensions["services"].submission_assignment_service
        eligible_users = {
            item.id: item
            for form in forms
            for item in assignment_service.eligible_users(db, form)
        }
        permission_slugs = {
            key: {
                form.slug for form in forms
                if current_app.extensions["services"].permission_service.has_permission(db, user, key, form=form)
            }
            for key in ("can_view_sensitive_data", "can_send_email", "can_make_decision")
        }
        decision_service = current_app.extensions["services"].decision_definition_service
        decision_options_by_submission = {
            item.id: decision_service.available_for_submission(item, scope="submission")
            for item in submissions
        }
        return render_template(
            "admin/submissions/all.html",
            submissions=submissions,
            form_by_slug=form_by_slug,
            filters=request.args,
            status_label=admin_status_label,
            status_options=status_options,
            pagination=pagination,
            pagination_urls=pagination_urls,
            can_edit_application_decision=can_edit_application_decision,
            forms=forms,
            sort_urls=sort_urls,
            assignment_users=sorted(eligible_users.values(), key=lambda item: item.email.casefold()),
            priorities=PRIORITIES,
            priority_labels=PRIORITY_LABELS,
            permission_slugs=permission_slugs,
            decision_options_by_submission=decision_options_by_submission,
            submission_decision_label=submission_decision_label,
            submission_status_label=submission_status_label,
            submission_step_label=submission_step_label,
        )


@bp.get("/submissions/archive")
@login_required
def submissions_archive():
    with db_session_factory()() as db:
        user = g.admin_user
        form_ids = current_app.extensions["services"].permission_service.form_ids_with_permission(
            db, user, "can_view_submissions"
        )
        forms = db.execute(select(Form).where(Form.id.in_(form_ids or [-1]))).scalars().all()
        form_by_slug = {form.slug: form for form in forms}
        restorable_form_ids = {
            form.id for form in forms if has_permission(db, "can_edit_form", form=form)
        }
        query = select(FormSubmission).where(FormSubmission.deleted_at.is_not(None))
        if user.role != ROLE_SUPER_ADMIN:
            query = query.where(FormSubmission.form_slug.in_(list(form_by_slug) or [""]))
        submissions = db.execute(
            query.order_by(FormSubmission.deleted_at.desc(), FormSubmission.id.desc())
            .execution_options(include_deleted_submissions=True)
        ).scalars().all()
        submissions, pagination = paginate_submissions(
            submissions, request.args.get("page"), request.args.get("per_page")
        )
        return render_template(
            "admin/submissions/archive.html", submissions=submissions,
            form_by_slug=form_by_slug, restorable_form_ids=restorable_form_ids,
            pagination=pagination,
            pagination_urls=_pagination_urls("admin.submissions_archive", pagination),
        )


@bp.get("/forms/<int:form_id>/submissions/archive/<int:submission_pk>")
@login_required
def submission_archive_detail(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        submission = db.execute(
            select(FormSubmission).where(
                FormSubmission.id == submission_pk,
                FormSubmission.form_slug == form.slug,
                FormSubmission.deleted_at.is_not(None),
            ).execution_options(include_deleted_submissions=True)
        ).scalar_one_or_none() or abort(404)
        files = db.execute(select(SubmissionFile).where(SubmissionFile.submission_id == submission.id)
                           .order_by(SubmissionFile.id)).scalars().all()
        decisions = db.execute(select(SubmissionDecision).where(SubmissionDecision.submission_id == submission.id)
                               .order_by(SubmissionDecision.id)).scalars().all()
        events = db.execute(select(SubmissionWorkflowEvent).where(SubmissionWorkflowEvent.submission_id == submission.id)
                            .order_by(SubmissionWorkflowEvent.id)).scalars().all()
        form_config = (
            submission.form_version.definition_json if submission.form_version else form.definition_json
        ) or {}
        detail_view = build_submission_detail_sections(
            form, submission, form_config,
            include_sensitive=has_permission(db, "can_view_sensitive_data", form=form),
            timezone_name=current_app.config.get("APP_TIMEZONE", "Europe/Warsaw"),
        )
        return render_template(
            "admin/submissions/archive_detail.html", form=form, submission=submission,
            files=files, decisions=decisions, events=events, detail_view=detail_view,
        )


@bp.post("/forms/<int:form_id>/submissions/archive/<int:submission_pk>/restore")
@login_required
def submission_restore(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        lock_form_seats(db, form.slug)
        submission = db.execute(
            select(FormSubmission).where(
                FormSubmission.id == submission_pk,
                FormSubmission.form_slug == form.slug,
                FormSubmission.deleted_at.is_not(None),
            ).execution_options(include_deleted_submissions=True).with_for_update()
        ).scalar_one_or_none() or abort(404)
        try:
            current_app.extensions["services"].submission_training_service.require_seats_for_restore(
                db, form, submission)
            submission.deleted_at = None
            submission.deleted_by_user_id = None
            db.commit()
        except TrainingSelectionError as exc:
            db.rollback()
            flash(str(exc), "error")
            return redirect(url_for("admin.submissions_archive"))
        except SQLAlchemyError:
            db.rollback()
            current_app.logger.exception("Nie udało się przywrócić zgłoszenia %s.", submission_pk)
            flash("Nie udało się przywrócić zgłoszenia.", "error")
            return redirect(url_for("admin.submissions_archive"))
    flash("Przywrócono zgłoszenie.", "success")
    return redirect(url_for("admin.submissions_archive"))


@bp.get("/forms/<int:form_id>/submissions")
@login_required
def submissions_list(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        fields = active_fields_for_form(db, form.id)
        assignment_service = current_app.extensions["services"].submission_assignment_service
        query = select(FormSubmission).where(FormSubmission.form_slug == form.slug, FormSubmission.deleted_at.is_(None))
        query = assignment_service.apply_filters(query, request.args, current_user_id=g.admin_user.id)
        submissions = db.execute(query).scalars().all()
        submissions = filter_submissions(
            submissions,
            request.args,
            timezone_name=current_app.config.get("APP_TIMEZONE", "Europe/Warsaw"),
        )
        submissions = filter_submissions_by_training(
            db, submissions, form, request.args.get("training_id")
        )
        checklist_status = str(request.args.get("checklist_status") or "").strip()
        if checklist_status in {"incomplete", "blocking_failure", "ready"}:
            checklist_service = current_app.extensions["services"].verification_checklist_service
            submissions = [
                item for item in submissions
                if checklist_service.status_for_submission(db, item) == checklist_status
            ]
        submissions = sort_submissions(submissions, request.args.get("sort") or "created_at", request.args.get("direction") or "desc")
        status_options = build_status_filter_options(form, submissions)
        filter_fields = build_filter_fields(fields, submissions)
        training_options = build_training_filter_options(db, form)
        submissions, pagination = paginate_submissions(
            submissions, request.args.get("page"), request.args.get("per_page")
        )
        pagination_urls = _pagination_urls("admin.submissions_list", pagination, form_id=form.id)
        sort_urls = _submission_sort_urls("admin.submissions_list", form_id=form.id)
        assignment_users = assignment_service.eligible_users(db, form)
        can_assign_submissions = assignment_service.can_assign(db, g.admin_user, form)
        list_permissions = {
            key: current_app.extensions["services"].permission_service.has_permission(db, g.admin_user, key, form=form)
            for key in (
                "can_make_decision", "can_return_for_correction", "can_edit_workflow",
                "can_send_email", "can_sign_office_agreement", "can_view_sensitive_data",
                "can_export_data",
            )
        }
        decision_service = current_app.extensions["services"].decision_definition_service
        decision_options_by_submission = {
            item.id: decision_service.available_for_submission(item, scope="submission")
            for item in submissions
        }
        return render_template(
            "admin/submissions/list.html",
            form=form,
            fields=fields,
            submissions=submissions,
            filters=request.args,
            submission_value=submission_value,
            filter_fields=filter_fields,
            training_options=training_options,
            officer_decisions=OFFICER_DECISIONS,
            can_edit_application_decision=can_edit_application_decision,
            decision_options_by_submission=decision_options_by_submission,
            submission_decision_label=submission_decision_label,
            submission_status_label=submission_status_label,
            submission_step_label=submission_step_label,
            status_label=lambda status: admin_status_label(status, form),
            status_options=status_options,
            pagination=pagination,
            pagination_urls=pagination_urls,
            sort_urls=sort_urls,
            assignment_users=assignment_users,
            can_assign_submissions=can_assign_submissions,
            **list_permissions,
            can_claim_submission=assignment_service.can_assign(db, g.admin_user, form),
            priorities=PRIORITIES,
            priority_labels=PRIORITY_LABELS,
            read_only=not can_manage_form(db, g.admin_user, form),
        )
@bp.route("/forms/<int:form_id>/submissions/export.csv", methods=["GET", "POST"])
@login_required
def submissions_export(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_export_data")
        fields = active_fields_for_form(db, form.id)
        query = select(FormSubmission).where(
            FormSubmission.form_slug == form.slug, FormSubmission.deleted_at.is_(None)
        )
        if request.method == "POST":
            raw_ids = request.form.getlist("submission_pk_ids")
            if not raw_ids or any(
                not value.isascii() or not value.isdecimal() or len(value) > 19
                or not 0 < int(value) <= 9223372036854775807
                for value in raw_ids
            ):
                abort(400)
            selected_ids = {int(value) for value in raw_ids}
            query = query.where(FormSubmission.id.in_(selected_ids))
        submissions = db.execute(query.order_by(FormSubmission.created_at)).scalars().all()
        if request.method == "POST" and len(submissions) != len(selected_ids):
            abort(400)
        can_view_sensitive = has_permission(db, "can_view_sensitive_data", form=form)
        classified = {
            field.name for field in fields
            if str(field.data_classification or "normal") != "normal"
        } | BUILTIN_SENSITIVE_FIELDS
        field_names = ["submission_id", "created_at", "process_status", *[field.name for field in fields]]
        output = StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=field_names, extrasaction="ignore")
        headers = {
            "submission_id": "Numer zgłoszenia",
            "created_at": "Data zgłoszenia",
            "process_status": "Status zgłoszenia",
        }

        for field in fields:
            headers[field.name] = _csv_safe(
                field.label or field.name
            )

        writer.writerow(headers)
        for submission in submissions:
            row = {
                "submission_id": _csv_safe(submission.submission_id),
                "created_at": _csv_safe(submission.created_at.isoformat() if submission.created_at else ""),
                "process_status": _csv_safe(submission.process_status),
            }
            for field in fields:
                value = (
                    submission_value(submission, field.name)
                    if can_view_sensitive or field.name not in classified
                    else "Dane ukryte — brak uprawnienia"
                )

                if field.type == "checkbox" and isinstance(value, list):
                    value = "; ".join(str(item) for item in value)

                row[field.name] = _csv_safe(value)
            writer.writerow(row)
        payload = output.getvalue().encode("utf-8-sig")
        return send_file(
            BytesIO(payload), mimetype="text/csv; charset=utf-8", as_attachment=True,
            download_name=f"zgloszenia_{form.slug}.csv",
        )


@bp.route("/forms/<int:form_id>/submissions/<int:submission_pk>", methods=["GET", "POST"])
@login_required
def submission_detail(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        submission = db.execute(select(FormSubmission).where(
            FormSubmission.id == submission_pk).with_for_update()).scalar_one_or_none() or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        from services.form_version_service import FormVersionError

        version_service = current_app.extensions["services"].form_version_service
        if submission.form_version_id or version_service.has_versions(db, form.id):
            try:
                if version_service.resolve_for_submission(db, submission) is None:
                    raise FormVersionError("Nieprawidłowe powiązanie wersji zgłoszenia.")
            except FormVersionError:
                current_app.logger.warning("Nieprawidłowe powiązanie wersji zgłoszenia")
                abort(409, description="Powiązanie wersji zgłoszenia wymaga wyjaśnienia.")
        if request.method == "POST":
            requested_status = request.form.get("process_status", "").strip()
            if requested_status and requested_status != submission.process_status:
                flash("Statusu nie można zmieniać ręcznie. Użyj kontrolowanej funkcji „Cofnij etap”.", "error")
                return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
            flash("Użyj aktywnej decyzji w odpowiedniej sekcji workflow.", "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        submission_data = {column.name: getattr(submission, column.name) for column in submission.__table__.columns}
        services = current_app.extensions["services"]
        submission_form_config = _submission_form_config(db, form, submission)
        files = services.submission_document_service.list_documents(submission.submission_id)
        workflow_history = services.submission_workflow_history_service.list_history(submission_data)
        decision_history = services.submission_decision_service.list_decisions(submission_data)
        assignment_history = db.execute(
            select(SubmissionAssignmentHistory)
            .where(SubmissionAssignmentHistory.submission_id == submission.id)
            .order_by(SubmissionAssignmentHistory.assigned_at.desc(), SubmissionAssignmentHistory.id.desc())
        ).scalars().all()
        assignment_users = services.submission_assignment_service.eligible_users(db, form)
        if submission.assigned_to and all(item.id != submission.assigned_to.id for item in assignment_users):
            assignment_users.append(submission.assigned_to)
        can_assign_submissions = services.submission_assignment_service.can_assign(db, g.admin_user, form)
        can_claim_submission = services.submission_assignment_service.can_assign(db, g.admin_user, form)
        can_review_agreement = services.beneficiary_agreement_service.can_review(db, submission)
        office_signed_agreement_view = {
            "folder": services.office_signed_agreement_service.folder_for_form(form),
            "expected_filename": str(submission.agreement_signed_filename or "").strip(),
            "available": submission.process_status == ProcessStatus.AGREEMENT_WAITING_FOR_OFFICE_SIGNATURE.value,
        }
        workflow_view = build_admin_workflow_view(
            submission,
            decisions=decision_history.get("decisions") or [],
            can_review_agreement=can_review_agreement,
            form_config=submission_form_config,
            events=workflow_history.get("events") or [],
        )
        can_view_sensitive_data = services.permission_service.has_permission(
            db, g.admin_user, "can_view_sensitive_data", form=form
        )
        detail_view = build_submission_detail_sections(
            form,
            submission,
            submission_form_config,
            include_sensitive=can_view_sensitive_data,
            timezone_name=current_app.config.get("APP_TIMEZONE", "Europe/Warsaw"),
        )
        training_field = get_training_selection_field(submission_form_config)
        participant_training_view = None
        if training_field:
            availability = TrainingAvailabilityService(
                services.submission_repository
            ).availability_for_field(
                form_slug=form.slug,
                field=training_field,
                current_submission_id=submission.submission_id,
            )
            training_selection_view = services.submission_training_service.selection_view(
                db,
                submission,
                training_field,
                availability,
                form=form,
            )
            participant_training_view = training_selection_view["summary"]
            participant_training_view["catalog"] = training_selection_view["catalog"]
            for item in participant_training_view["items"]:
                item["agreement_url"] = (
                    url_for("documents.download_pdf", slug=form.slug, filename=item["agreement_filename"], token=participant_link_token(submission, purpose='admin_view'))
                    if item.get("agreement_filename") else ""
                )
                item["signed_agreement_url"] = (
                    url_for("documents.download_signed_pdf", slug=form.slug, filename=item["signed_agreement_filename"], token=participant_link_token(submission, purpose='admin_view'))
                    if item.get("signed_agreement_filename") and not item.get("office_signed_agreement_filename") else ""
                )
                item["office_signed_agreement_url"] = (
                    url_for("documents.download_office_signed_agreement", slug=form.slug,
                            submission_id=submission.submission_id, training_key=item["id"],
                            token=participant_link_token(submission, purpose='admin_view'))
                    if item.get("office_signed_agreement_filename") else ""
                )
            currency = str(training_field.get("currency") or "PLN")
            participant_training_view.update(
                limit_total_formatted=format_price_pln(
                    participant_training_view["limit_total"], currency
                )
                if participant_training_view["limit_total"] is not None
                else None,
                limit_used_formatted=format_price_pln(
                    participant_training_view["limit_used"], currency
                ),
                limit_remaining_formatted=format_price_pln(
                    participant_training_view["limit_remaining"], currency
                )
                if participant_training_view["limit_remaining"] is not None
                else None,
                limit_pending_formatted=format_price_pln(
                    participant_training_view["limit_pending"], currency
                ),
            )
            db.commit()
        can_manage = can_manage_form(db, g.admin_user, form.id)
        action_permissions = {
            key: services.permission_service.has_permission(db, g.admin_user, key, form=form)
            for key in (
                "can_return_for_correction", "can_manage_documents", "can_sign_office_agreement",
                "can_send_email", "can_edit_workflow",
            )
        }
        audit_pending = pending_audit_state(submission)
        audit_retry_permission = str(audit_pending.get("required_permission") or "can_edit_workflow")
        can_retry_required_audit = bool(audit_pending) and services.permission_service.has_permission(
            db,
            g.admin_user,
            audit_retry_permission,
            form=form,
        )
        if audit_pending:
            action_permissions = {key: False for key in action_permissions}
        correction_available = (
            not audit_pending
            and
            action_permissions["can_return_for_correction"]
            and services.submission_correction_service.can_return_for_correction(
                submission, submission_form_config,
            )
        )
        is_agreement_blocked = (
            submission.process_status == ProcessStatus.AGREEMENT_BLOCKED.value
            or str(submission.agreement_blocked or "").strip().lower() == "tak"
        )
        block_data = dict(submission.data_json or {})
        blocked_agreement_view = {
            "is_blocked": is_agreement_blocked,
            "reason": str(submission.agreement_block_reason or "").strip(),
            "blocked_at": block_data.get("_agreement_blocked_at"),
            "source": str(block_data.get("_agreement_block_source") or "Warunki deklaracji"),
            "can_manage": not audit_pending and any((action_permissions["can_return_for_correction"], action_permissions["can_edit_workflow"], services.permission_service.has_permission(db, g.admin_user, "can_make_decision", form=form), g.admin_user.role == ROLE_SUPER_ADMIN)),
            "can_unblock": not audit_pending and can_manage and g.admin_user.role == ROLE_SUPER_ADMIN,
            "can_reject_final": not audit_pending and services.permission_service.has_permission(db, g.admin_user, "can_make_decision", form=form),
        }
        rollback_options = []
        if not audit_pending and action_permissions["can_edit_workflow"]:
            rollback_options = services.submission_stage_rollback_service.get_allowed_targets(
                db,
                submission,
                actor_role=g.admin_user.role,
                authorized=True,
                form_config=submission_form_config,
            )
        manual_stage_options = [step for step in
            (submission_form_config.get("workflow") or {}).get("steps") or []
            if isinstance(step, dict) and step.get("id")
            and step.get("active", True) is not False
            and (step.get("status") or step.get("status_code"))]
        correspondence_logs = db.execute(
            select(EmailLog)
            .where(
                (EmailLog.submission_id == submission.id)
                | (EmailLog.public_submission_id == submission.submission_id)
            )
            .order_by(EmailLog.created_at.desc(), EmailLog.id.desc())
        ).scalars().all()
        template_ids = {item.template_id for item in correspondence_logs if item.template_id}
        sender_ids = {item.sent_by_id for item in correspondence_logs if item.sent_by_id}
        template_names = {
            item.id: item.name
            for item in db.execute(select(MailTemplate).where(MailTemplate.id.in_(template_ids))).scalars().all()
        } if template_ids else {}
        sender_names = {
            item.id: item.email
            for item in db.execute(select(User).where(User.id.in_(sender_ids))).scalars().all()
        } if sender_ids else {}
        correspondence = [
            {
                "log": item,
                "template_name": template_names.get(item.template_id, "System / bez szablonu"),
                "sender_name": sender_names.get(item.sent_by_id, "System"),
            }
            for item in correspondence_logs
        ]
        submission_consents = [
            {
                "record": item,
                "audit_description": services.compliance_service.audit_description(item),
                "regulation_url": (
                    url_for(
                        "admin.regulation_version_download",
                        form_id=form.id,
                        regulation_version_id=item.regulation_version_id,
                    )
                    if item.regulation_version_id
                    else ""
                ),
            }
            for item in submission.consents
        ]
        attachment_labels = {
            str(item.get("name")): str(item.get("label") or item.get("name"))
            for item in submission_form_config.get("fields", [])
            if isinstance(item, dict) and item.get("type") in {"file", "attachment"}
        }
        submission_file_rows = services.submission_repository.list_submission_files(
            submission.submission_id
        )
        participant_attachments = sorted(
            (item for item in submission_file_rows if str(item.get("field_key") or "")),
            key=lambda item: (
                str(item.get("field_key") or ""),
                -int(item.get("attachment_version") or 0),
                -int(item.get("id") or 0),
            ),
        )
        checklist_service = services.verification_checklist_service
        can_review_checklist = checklist_service.can_review(db, g.admin_user, form)
        can_make_decision = checklist_service.can_make_decision(db, g.admin_user, form)
        can_view_sensitive_data = checklist_service.can_view_sensitive_data(db, g.admin_user, form)
        checklist_view = checklist_service.build_submission_view(
            db, submission, include_sensitive=can_view_sensitive_data
        )
        decision_definition_service = services.decision_definition_service
        available_decisions = decision_definition_service.available_for_submission(submission, scope="submission")
        repeatable_groups = decision_definition_service.repeatable_groups(submission)
        repeatable_item_decisions = decision_definition_service.item_history(db, submission.id)
        evidence_files = sorted(
            submission_file_rows,
            key=lambda item: int(item.get("id") or 0),
            reverse=True,
        )
        note_service = services.submission_internal_note_service
        can_view_internal_notes = note_service.can_view(db, g.admin_user, form)
        can_add_internal_notes = note_service.can_add(db, g.admin_user, form)
        can_manage_internal_notes = note_service.can_manage(db, g.admin_user, form)
        notes_search = str(request.args.get("notes_q") or "").strip()
        internal_notes = note_service.list_notes(
            db, submission, search=notes_search, form=form, viewer=g.admin_user
        ) if can_view_internal_notes else []
        deadline_rows = db.execute(
            select(SubmissionStepDeadline)
            .where(SubmissionStepDeadline.submission_id == submission.id)
            .order_by(SubmissionStepDeadline.entered_at.desc(), SubmissionStepDeadline.id.desc())
        ).scalars().all()
        workflow_sla_service = services.workflow_sla_service
        deadline_history = [
            {
                "row": row,
                "view": workflow_sla_service.state(row),
                "duration_hours": round(((row.completed_at or datetime.now(timezone.utc)).replace(tzinfo=row.entered_at.tzinfo) - row.entered_at).total_seconds() / 3600, 2),
            }
            for row in deadline_rows
        ]
        if not can_view_sensitive_data:
            files = []
            evidence_files = []
            participant_attachments = []
            correspondence = []
            if participant_training_view:
                for training in (*participant_training_view.get("active_items", []), *participant_training_view.get("history_items", [])):
                    for key in list(training):
                        if key.endswith("_url"):
                            training[key] = ""
        return render_template(
            "admin/submissions/detail.html",
            conditional_missing=(services.form_version_service.submission_data_errors(
                submission, submission_form_config, db=db) if submission.form_version_id and can_view_sensitive_data else {}),
            conditional_steps=(submission_form_config.get("workflow") or {}).get("steps") or [],
            form=form,
            submission=submission,
            detail_view=detail_view,
            files=files,
            signature_reviews=[file for file in files if is_pending(file)]
            if services.permission_service.has_permission(db, g.admin_user, "can_make_decision", form=form) else [],
            workflow_history=workflow_history,
            form_version_label=submission.form_version.version_label if submission.form_version else "—",
            form_version_updated_at=submission.form_version.published_at if submission.form_version else None,
            previous_form_version_label=(submission.form_version.source_version.version_label
                                         if submission.form_version and submission.form_version.source_version else ""),
            version_upgrade_events=[item for item in workflow_history.get("events") or [] if item.get("source") == "form_version_upgrade"],
            version_upgrade_state=(submission.data_json or {}).get("_form_version_upgrade") or {},
            decision_history=decision_history,
            workflow_view=workflow_view,
            composite_document=services.document_service.document_workflow.view(
                services.submission_repository.get_by_id(submission.submission_id), submission_form_config, signer="office"
            ) if services.permission_service.has_permission(db, g.admin_user, "can_make_decision", form=form) else None,
            rollback_options=rollback_options,
            manual_stage_options=manual_stage_options,
            correction_available=correction_available,
            blocked_agreement_view=blocked_agreement_view,
            office_signed_agreement_view=office_signed_agreement_view,
            participant_training_view=participant_training_view,
            correspondence=correspondence,
            submission_consents=submission_consents,
            participant_attachments=participant_attachments,
            attachment_labels=attachment_labels,
            status_label=lambda status: admin_status_label(status, form),
            read_only=not can_manage,
            assignment_history=assignment_history,
            assignment_users=assignment_users,
            can_assign_submissions=can_assign_submissions,
            can_claim_submission=can_claim_submission,
            priorities=PRIORITIES,
            priority_labels=PRIORITY_LABELS,
            checklist_view=checklist_view,
            checklist_evidence_files=evidence_files,
            can_review_checklist=can_review_checklist,
            can_make_decision=can_make_decision,
            available_decisions=available_decisions,
            repeatable_groups=repeatable_groups,
            repeatable_item_decisions=repeatable_item_decisions,
            can_view_sensitive_data=can_view_sensitive_data,
            can_edit_submission=not audit_pending and can_manage and can_view_sensitive_data and not submission_edit_block_reason(submission, files),
            can_retry_required_audit=can_retry_required_audit,
            **action_permissions,
            internal_notes=internal_notes,
            notes_search=notes_search,
            can_view_internal_notes=can_view_internal_notes,
            can_add_internal_notes=can_add_internal_notes,
            can_manage_internal_notes=can_manage_internal_notes,
            deadline_history=deadline_history,
        )


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/retry-pdf")
@login_required
def submission_pdf_retry(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_manage_documents")
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        if not has_pending_pdf_generation({
            "process_status": submission.process_status,
            "data_json": submission.data_json,
        }):
            flash("To zgłoszenie nie oczekuje na ponowienie generowania PDF.", "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        public_submission_id = submission.submission_id
        form_config = _submission_form_config(db, form, submission)

    try:
        current_app.extensions["services"].submission_service.retry_form_pdf_generation(
            public_submission_id,
            form_config,
        )
    except ValueError as exc:
        flash(str(exc), "error")
    except Exception as exc:
        current_app.logger.error(
            "submission_pdf_retry_failed submission_id=%s error_type=%s",
            public_submission_id,
            type(exc).__name__,
        )
        flash("Nie udało się ponownie przygotować PDF. Stan zgłoszenia został zachowany.", "error")
    else:
        flash("PDF został przygotowany, a proces zgłoszenia wznowiony.", "success")
    return redirect(url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk))


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/participant-links/revoke")
@login_required
def submission_participant_links_revoke(form_id: int, submission_pk: int):
    """SEC-021: revoke every participant link of a submission (sent e-mails included)."""
    services = current_app.extensions["services"]
    if not services.access_token_service.hashed_storage:
        flash("Unieważnianie linków wymaga bazy danych.", "error")
        return redirect(url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk))
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_return_for_correction")
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        revoked = services.access_token_service.revoke(submission.submission_id, db=db)
        db.commit()
        public_submission_id, form_slug = submission.submission_id, submission.form_slug
    services.audit_log_service.log_event(
        "PARTICIPANT_LINKS_REVOKED", public_submission_id, form_slug,
        actor=str(getattr(g.admin_user, "username", "") or getattr(g.admin_user, "id", "admin")),
        metadata={"revoked_count": revoked},
    )
    flash("Linki uczestnika zostały unieważnione. Nowy link trafi do uczestnika z kolejną wiadomością.", "success")
    return redirect(url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk))


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/retry-audit")
@login_required
def submission_audit_retry(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        marker = pending_audit_state(submission)
        if not marker:
            flash("To zgłoszenie nie oczekuje na ponowienie audytu.", "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        permission = str(marker.get("required_permission") or "can_edit_workflow")
        ensure_form_access(db, form.id, permission=permission)
        audit = current_app.extensions["services"].audit_log_service
        continuation = dict(marker.get("continuation") or {})
        continuation["_audit_operation_id"] = str(marker.get("operation_id") or "")
        durable_continuation = bool(continuation.get("kind"))
        try:
            if not marker.get("audit_complete"):
                audit.write_pending(marker)
            if durable_continuation:
                audit.mark_audit_complete(submission, str(marker.get("operation_id") or ""))
            else:
                audit.clear_pending(submission, str(marker.get("operation_id") or ""))
            db.commit()
        except Exception as exc:
            db.rollback()
            current_app.logger.error(
                "required_audit_retry_failed submission_id=%s error_type=%s",
                submission.submission_id,
                type(exc).__name__,
            )
            flash("Nie udało się zapisać obowiązkowego audytu. Spróbuj ponownie później.", "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))

        continuation_failed = False
        if continuation.get("kind") == "returned_for_correction" and continuation.get("send_email"):
            try:
                mail_result = current_app.extensions["services"].mail_dispatch_service.dispatch_returned_for_correction(
                    submission.submission_id,
                    reason=str(continuation.get("reason") or ""),
                    message_to_user=str(continuation.get("message_to_user") or ""),
                    cleared=bool(continuation.get("cleared")),
                    recipient=str(continuation.get("recipient") or ""),
                    operation_id=str(marker.get("operation_id") or ""),
                )
                already_recorded = mail_result.error_message == "Wiadomość została już trwale zarejestrowana."
                if (continuation.get("recipient") and mail_result.status not in {"sent", "queued"}
                        and not already_recorded and not mail_result.skipped_by_policy):
                    continuation_failed = True
            except Exception as exc:
                continuation_failed = True
                current_app.logger.exception(
                    "required_audit_continuation_mail_failed submission_id=%s error=%s",
                    submission.submission_id,
                    exc.__class__.__name__,
                )
                flash("Audyt zapisano, ale wiadomość e-mail wymaga ręcznego ponowienia.", "warning")
        elif continuation.get("kind") == "blocked_agreement_rejection" and continuation.get("send_notification"):
            result = current_app.extensions["services"].mail_dispatch_service.dispatch_decision_email(
                submission.submission_id,
                "rejected",
            )
            if result.status not in {"sent", "queued", "skipped"}:
                continuation_failed = True
                flash("Audyt zapisano, ale wiadomość e-mail nie została wysłana.", "warning")
        elif continuation.get("kind") == "office_signed_agreement" and continuation.get("send_notification"):
            decision = db.get(SubmissionDecision, int(continuation.get("decision_id") or 0))
            if decision is None or decision.submission_id != submission.id:
                continuation_failed = True
                flash("Audyt zapisano, ale nie znaleziono decyzji wymaganej do wysyłki.", "warning")
            else:
                result = type("OfficeMailResult", (), {
                    "decision_record": decision,
                    "decision_status": ProcessStatus.AGREEMENT_SIGNED_BY_OFFICE.value,
                    "training_ids": tuple(str(item) for item in continuation.get("training_ids") or ()),
                })()
                _notify_beneficiary_agreement_decision(db, form, submission, result)
        elif continuation.get("kind") in {
            "training_agreement_signed_upload",
            "composite_training_agreement_signed_upload",
            "composite_office_agreement_signed_upload",
        }:
            try:
                current_app.extensions["services"].document_service.resume_training_agreement_upload(
                    submission.submission_id,
                    continuation,
                )
            except Exception as exc:
                continuation_failed = True
                current_app.logger.exception(
                    "required_audit_training_agreement_continuation_failed submission_id=%s error=%s",
                    submission.submission_id,
                    exc.__class__.__name__,
                )
                flash(
                    "Audyt zapisano, ale dalszy workflow lub powiadomienie wymaga ręcznej interwencji.",
                    "warning",
                )
        elif continuation.get("kind") in {
            "officer_decision",
            "repeatable_item_decision",
            "workflow_transition",
        }:
            try:
                _resume_audited_workflow_continuation(db, form, submission, continuation)
            except Exception as exc:
                db.rollback()
                continuation_failed = True
                current_app.logger.exception(
                    "required_audit_workflow_continuation_failed submission_id=%s error=%s",
                    submission.submission_id,
                    exc.__class__.__name__,
                )
                flash(
                    "Audyt zapisano, ale dalszy workflow lub powiadomienie wymaga ręcznej interwencji.",
                    "warning",
                )
        if durable_continuation and continuation_failed:
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        if durable_continuation and not continuation_failed:
            _finish_required_audit_continuation(db, submission, marker)
        flash("Obowiązkowy audyt został zapisany; blokada operacji została usunięta.", "success")
        return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))


@bp.route("/forms/<int:form_id>/submissions/<int:submission_pk>/edit", methods=["GET", "POST"])
@login_required
def submission_edit(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_edit_form")
        services = current_app.extensions["services"]
        if not services.permission_service.has_permission(db, g.admin_user, "can_view_submissions", form=form):
            abort(403)
        if not services.permission_service.has_permission(db, g.admin_user, "can_view_sensitive_data", form=form):
            abort(403)
        submission = (
            db.execute(select(FormSubmission).where(FormSubmission.id == submission_pk).with_for_update()).scalar_one_or_none()
            if request.method == "POST" else db.get(FormSubmission, submission_pk)
        ) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        config = _submission_form_config(db, form, submission)
        definition = editable_submission_definition(config)
        errors = {}
        form_error = ""
        qualification_confirmation = None
        response_status = 200
        values = submission_answer_values(submission, config)
        if request.method == "POST":
            response_status = 400
            try:
                result = update_submission_answers(
                    db, submission, config, request.form, actor=g.admin_user, services=services,
                )
            except RuntimeError:
                db.rollback()
                current_app.logger.exception("admin_submission_edit_failed submission_pk=%s", submission_pk)
                result = {"ok": False, "errors": {"form": "Nie udało się bezpiecznie zapisać zgłoszenia. Dane nie zostały zmienione."}}
                response_status = 503
            if result["ok"]:
                flash("Zapisano dane zgłoszenia.", "success")
                return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
            values = values_for_rerender(definition, request.form, saved_values=values)
            if result.get("requires_qualification_confirmation"):
                response_status = 200
                before_results = {str(item.get("id")): item for item in result["qualification_before"]["results"]}
                transitions = []
                for after_item in result["qualification_after"]["results"]:
                    prior = before_results.get(str(after_item.get("id")))
                    if prior is not None and prior.get("passed") != after_item.get("passed"):
                        transitions.append({
                            "label": after_item.get("field_label") or after_item.get("field_name") or "Warunek kwalifikujący",
                            "before": bool(prior.get("passed")),
                            "after": bool(after_item.get("passed")),
                        })
                labels = {str(field.get("name")): field.get("label") or field.get("name")
                          for field in definition.get("fields") or [] if field.get("name")}
                qualification_confirmation = {
                    "changed_fields": [labels.get(name, name) for name in result["changed"]],
                    "transitions": transitions,
                }
            else:
                errors = result["errors"]
                form_error = errors.get("form") or "Sprawdź pola oznaczone poniżej."
        response = make_response(render_template(
            "form_page.html", slug=form.slug, form_meta={}, form_definition=definition,
            errors=errors, values=values, form_error=form_error,
            form_action=url_for("admin.submission_edit", form_id=form.id, submission_pk=submission.id),
            admin_edit_mode=True,
            qualification_confirmation=qualification_confirmation,
            admin_back_url=url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id),
        ), response_status)
        response.headers["Cache-Control"] = "no-store, private"
        return response


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/internal-notes")
@login_required
def submission_internal_note_create(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        service = current_app.extensions["services"].submission_internal_note_service
        try:
            service.create(
                db, submission, form, author=g.admin_user,
                content=request.form.get("content", ""),
                is_important=request.form.get("is_important") == "on",
                parent_note_id=(int(request.form["parent_note_id"]) if str(request.form.get("parent_note_id") or "").isdigit() else None),
            )
            db.commit()
            flash("Dodano notatkę wewnętrzną.", "success")
        except SubmissionInternalNotePermissionError:
            db.rollback()
            abort(403)
        except SubmissionInternalNoteError as exc:
            db.rollback()
            flash(str(exc), "error")
    return redirect(url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk) + "#internal-notes")


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/internal-notes/<int:note_id>/edit")
@login_required
def submission_internal_note_edit(form_id: int, submission_pk: int, note_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        note = db.get(SubmissionInternalNote, note_id) or abort(404)
        if submission.form_slug != form.slug or note.submission_id != submission.id:
            abort(404)
        service = current_app.extensions["services"].submission_internal_note_service
        try:
            service.edit(
                db, submission, form, note, editor=g.admin_user,
                content=request.form.get("content", ""),
                is_important=request.form.get("is_important") == "on",
            )
            db.commit()
            flash("Zapisano poprawkę notatki wraz z historią.", "success")
        except SubmissionInternalNotePermissionError:
            db.rollback()
            abort(403)
        except SubmissionInternalNoteError as exc:
            db.rollback()
            flash(str(exc), "error")
    return redirect(url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk) + "#internal-notes")


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/internal-notes/<int:note_id>/archive")
@login_required
def submission_internal_note_archive(form_id: int, submission_pk: int, note_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        note = db.get(SubmissionInternalNote, note_id) or abort(404)
        if submission.form_slug != form.slug or note.submission_id != submission.id:
            abort(404)
        service = current_app.extensions["services"].submission_internal_note_service
        try:
            service.archive(db, submission, form, note, actor=g.admin_user)
            db.commit()
            flash("Notatka została zarchiwizowana.", "success")
        except SubmissionInternalNotePermissionError:
            db.rollback()
            abort(403)
        except SubmissionInternalNoteError as exc:
            db.rollback()
            flash(str(exc), "error")
    return redirect(url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk) + "#internal-notes")


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/checklist")
@login_required
def submission_checklist_update(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        item = db.get(VerificationChecklistItemDefinition, int(request.form.get("item_id") or 0)) or abort(404)
        try:
            current_app.extensions["services"].verification_checklist_service.save_result(
                db, submission, item,
                result=request.form.get("result", "pending"),
                comment=request.form.get("comment", ""),
                evidence_file_ids=[int(value) for value in request.form.getlist("evidence_file_id") if str(value).isdigit()],
                officer=g.admin_user,
            )
            db.commit()
            flash("Zapisano wynik weryfikacji.", "success")
        except VerificationChecklistPermissionError:
            db.rollback()
            abort(403)
        except VerificationChecklistError as exc:
            db.rollback()
            flash(str(exc), "error")
    return redirect(url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk) + "#verification-checklists")


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/assignment")
@login_required
def submission_assignment_update(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        submission = db.execute(
            select(FormSubmission).where(
                FormSubmission.id == submission_pk,
                FormSubmission.form_slug == form.slug,
            ).with_for_update()
        ).scalar_one_or_none() or abort(404)
        raw_assignee = str(request.form.get("assigned_to_user_id") or "").strip()
        assignee_id = int(raw_assignee) if raw_assignee.isdigit() else None
        service = current_app.extensions["services"].submission_assignment_service
        try:
            service.assign(
                db, submission, form, assignee_id=assignee_id, actor=g.admin_user,
                reason=request.form.get("assignment_reason", ""), source="manual",
            )
            service.update_case_metadata(
                submission,
                priority=str(request.form.get("priority") or "normal"),
                due_at=_parse_due_at(request.form.get("due_at", "")),
            )
            db.commit()
        except SubmissionAssignmentPermissionError:
            db.rollback()
            abort(403)
        except SubmissionAssignmentError as exc:
            db.rollback()
            flash(str(exc), "error")
        else:
            flash("Przydział i parametry sprawy zostały zapisane.", "success")
    return redirect(_safe_next_target() or url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk))


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/claim")
@login_required
def submission_assignment_claim(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        submission = db.execute(
            select(FormSubmission).where(
                FormSubmission.id == submission_pk,
                FormSubmission.form_slug == form.slug,
            ).with_for_update()
        ).scalar_one_or_none() or abort(404)
        try:
            current_app.extensions["services"].submission_assignment_service.claim(
                db, submission, form, actor=g.admin_user
            )
            db.commit()
        except SubmissionAssignmentPermissionError:
            db.rollback()
            abort(403)
        except SubmissionAssignmentError as exc:
            db.rollback()
            flash(str(exc), "error")
        else:
            flash("Sprawa została przejęta.", "success")
    return redirect(_safe_next_target() or url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk))


@bp.post("/forms/<int:form_id>/submissions/assign-selected")
@login_required
def submissions_assignment_update(form_id: int):
    raw_ids = request.form.getlist("submission_pk_ids")
    submission_ids = [int(item) for item in raw_ids if str(item).isdigit()]
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        service = current_app.extensions["services"].submission_assignment_service
        if not service.can_assign(db, g.admin_user, form):
            abort(403)
        raw_assignee = str(request.form.get("assigned_to_user_id") or "").strip()
        assignee_id = int(raw_assignee) if raw_assignee.isdigit() else None
        submissions = db.execute(
            select(FormSubmission).where(
                FormSubmission.id.in_(submission_ids),
                FormSubmission.form_slug == form.slug,
            ).with_for_update()
        ).scalars().all()
        try:
            changed = 0
            for submission in submissions:
                changed += service.assign(
                    db, submission, form, assignee_id=assignee_id, actor=g.admin_user,
                    reason=request.form.get("assignment_reason", ""), source="manual",
                ) is not None
            db.commit()
        except SubmissionAssignmentError as exc:
            db.rollback()
            flash(str(exc), "error")
        else:
            flash(f"Zmieniono prowadzącego dla {changed} spraw.", "success")
    return redirect(_safe_next_target() or url_for("admin.submissions_list", form_id=form_id))


@bp.get("/forms/<int:form_id>/regulation/download")
@login_required
def form_regulation_download(form_id: int):
    """Current file for the form editor; works also for disabled forms and confidential files."""
    with db_session_factory()() as db:
        regulation = ensure_form_access(db, form_id, manage=True).regulation or abort(404)
        path = Path(regulation.storage_path)
        if not path.is_file():
            abort(404)
        response = send_file(path, mimetype=regulation.mime_type or None, download_name=regulation.original_filename)
        response.headers["Cache-Control"] = "private, no-store"
        return response


@bp.get("/forms/<int:form_id>/regulations/versions/<int:regulation_version_id>/download")
@login_required
def regulation_version_download(form_id: int, regulation_version_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        version = db.get(FormRegulationVersion, regulation_version_id) or abort(404)
        if version.form_id != form.id:
            abort(404)
        path = Path(version.storage_path)
        if not path.is_file():
            abort(404)
        return send_file(path, mimetype=version.mime_type or None, download_name=version.original_filename)


@bp.get("/forms/<int:form_id>/submissions/<int:submission_pk>/attachments/<int:file_id>/download")
@login_required
def participant_attachment_download(form_id: int, submission_pk: int, file_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        attachment = db.get(SubmissionFile, file_id) or abort(404)
        if submission.form_slug != form.slug or attachment.submission_id != submission.id or not attachment.field_key:
            abort(404)
        field = db.execute(select(FormField).where(
            FormField.form_id == form.id, FormField.name == attachment.field_key
        )).scalar_one_or_none()
        classifications = {attachment.data_classification or "normal", field.data_classification if field else "normal"}
        if any(classification != "normal" for classification in classifications) and not has_permission(
            db, "can_view_sensitive_data", form=form
        ):
            abort(403)
        content = current_app.extensions["services"].storage.read_bytes(attachment.storage_path)
        return send_file(
            BytesIO(content),
            mimetype=attachment.mime_type or "application/octet-stream",
            as_attachment=True,
            download_name=Path(attachment.original_filename or attachment.filename).name,
        )


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/attachments/<int:file_id>/status")
@login_required
def participant_attachment_status(form_id: int, submission_pk: int, file_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_manage_documents")
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        attachment = db.get(SubmissionFile, file_id) or abort(404)
        if submission.form_slug != form.slug or attachment.submission_id != submission.id or not attachment.field_key:
            abort(404)
        try:
            current_app.extensions["services"].audit_log_service.require_no_pending(submission)
        except AuditPendingError as exc:
            flash(str(exc), "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        status = str(request.form.get("attachment_status") or "").strip()
        if status not in {"valid", "requires_correction"}:
            abort(400)
        attachment.status = status
        attachment.rejection_reason = str(request.form.get("reason") or "").strip() if status == "requires_correction" else ""
        db.commit()
        flash("Status załącznika został zaktualizowany.", "success")
        return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id) + "#participant-attachments")


@bp.post("/submissions/<submission_id>/rollback-stage")
@login_required
def submission_stage_rollback(submission_id: str):
    public_submission_id = str(submission_id or "").strip()
    with db_session_factory()() as db:
        submission = db.execute(
            select(FormSubmission).where(FormSubmission.submission_id == public_submission_id)
        ).scalar_one_or_none()
        if submission is None:
            abort(404)
        form = db.execute(select(Form).where(Form.slug == submission.form_slug)).scalar_one_or_none()
        if form is None:
            abort(404)
        ensure_form_access(db, form.id, permission="can_edit_workflow")

        target_status = request.form.get("target_status", "").strip()
        reason = request.form.get("rollback_reason", "").strip()
        send_notification = request.form.get("send_notification") == "on"
        _require_email_permission(db, form, send_notification)
        service = current_app.extensions["services"].submission_stage_rollback_service
        submission_form_config = _submission_form_config(db, form, submission)
        previous_step = str(submission.workflow_step or submission.workflow_stage or "")
        try:
            current_app.extensions["services"].audit_log_service.require_no_pending(submission)
            result = service.rollback(
                db,
                submission,
                target_status=target_status,
                reason=reason,
                actor=g.admin_user,
                authorized=True,
                form_config=submission_form_config,
            )
            current_app.extensions["services"].workflow_sla_service.transition(
                db,
                submission,
                previous_step=previous_step,
                new_step=str(submission.workflow_step or submission.workflow_stage or ""),
                form_config=submission_form_config,
            )
            db.commit()
        except (AuditPendingError, StageRollbackError) as exc:
            db.rollback()
            flash(str(exc), "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        except SQLAlchemyError:
            db.rollback()
            current_app.logger.exception(
                "submission_stage_rollback_failed public_submission_id=%s",
                submission.submission_id,
            )
            flash("Nie udało się cofnąć etapu. Spróbuj ponownie.", "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))

        current_app.logger.info(
            "submission_stage_rollback public_submission_id=%s internal_submission_id=%s "
            "previous_status=%s new_status=%s actor_role=%s superseded_files=%s",
            submission.submission_id,
            submission.id,
            result.previous_status,
            result.new_status,
            g.admin_user.role,
            result.superseded_files,
        )

        mail_result = None
        if send_notification:
            if not str(submission.email or "").strip():
                flash("Etap cofnięto, ale użytkownik nie ma adresu e-mail — powiadomienie nie zostało wysłane.", "warning")
            else:
                try:
                    mail_result = _send_stage_rollback_email(db, form, submission, reason, result.new_status)
                    db.commit()
                except Exception as exc:
                    db.rollback()
                    current_app.logger.exception(
                        "stage_rollback_mail_failed public_submission_id=%s error=%s",
                        submission.submission_id,
                        exc.__class__.__name__,
                    )
                    mail_result = None
                if mail_result is None:
                    flash("Etap cofnięto, ale nie udało się przygotować powiadomienia e-mail.", "warning")
                elif mail_result.status != "sent" and not mail_result.skipped_by_policy:
                    flash(
                        "Etap cofnięto, ale powiadomienie e-mail nie zostało wysłane: "
                        + (mail_result.error_message or "brak szczegółów błędu"),
                        "warning",
                    )

        flash(
            f"Cofnięto etap zgłoszenia do: {admin_status_label(result.new_status, form)}.",
            "success",
        )
        return redirect(_safe_next_target() or url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))


@bp.post("/submissions/<submission_id>/agreement/unblock")
@login_required
@role_required(ROLE_SUPER_ADMIN)
def submission_agreement_unblock(submission_id: str):
    with db_session_factory()() as db:
        submission = db.execute(
            select(FormSubmission).where(FormSubmission.submission_id == str(submission_id).strip())
        ).scalar_one_or_none()
        if submission is None:
            abort(404)
        form = db.execute(select(Form).where(Form.slug == submission.form_slug)).scalar_one_or_none()
        if form is None:
            abort(404)
        ensure_form_access(db, form.id, manage=True)
        reason = request.form.get("reason", "").strip()
        try:
            current_app.extensions["services"].audit_log_service.require_no_pending(submission)
            result = current_app.extensions["services"].blocked_agreement_admin_service.unblock(
                db,
                submission,
                reason=reason,
                actor=g.admin_user,
            )
            audit_marker = _stage_blocked_agreement_audit(
                "AGREEMENT_UNBLOCKED",
                submission,
                result,
                reason=reason,
                permission="can_edit_workflow",
            )
            db.commit()
        except (AuditPendingError, BlockedAgreementActionError, PermissionError) as exc:
            db.rollback()
            flash(str(exc), "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        except SQLAlchemyError:
            db.rollback()
            current_app.logger.exception(
                "manual_agreement_unblock_failed public_submission_id=%s",
                submission.submission_id,
            )
            flash("Nie udało się odblokować umowy. Spróbuj ponownie.", "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))

        if not _complete_required_audit(db, submission, audit_marker):
            flash("Umowa została odblokowana, ale obowiązkowy audyt oczekuje na ponowienie.", "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        flash("Umowa została odblokowana i może przejść do generowania.", "success")
        return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))


@bp.post("/submissions/<submission_id>/reject-final")
@login_required
def submission_reject_final(submission_id: str):
    with db_session_factory()() as db:
        submission = db.execute(
            select(FormSubmission).where(FormSubmission.submission_id == str(submission_id).strip())
        ).scalar_one_or_none()
        if submission is None:
            abort(404)
        form = db.execute(select(Form).where(Form.slug == submission.form_slug)).scalar_one_or_none()
        if form is None:
            abort(404)
        ensure_form_access(db, form.id, permission="can_make_decision")
        reason = request.form.get("reason", "").strip()
        send_notification = request.form.get("send_notification") == "on"
        _require_email_permission(db, form, send_notification)
        try:
            current_app.extensions["services"].audit_log_service.require_no_pending(submission)
            result = current_app.extensions["services"].blocked_agreement_admin_service.reject_final(
                db,
                submission,
                reason=reason,
                actor=g.admin_user,
                email_requested=send_notification,
                authorized=True,
            )
            audit_marker = _stage_blocked_agreement_audit(
                "AGREEMENT_BLOCK_REJECTED_FINAL",
                submission,
                result,
                reason=reason,
                permission="can_make_decision",
                continuation={
                    "kind": "blocked_agreement_rejection",
                    "send_notification": send_notification,
                },
            )
            db.commit()
        except (AuditPendingError, BlockedAgreementActionError, PermissionError) as exc:
            db.rollback()
            flash(str(exc), "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        except SQLAlchemyError:
            db.rollback()
            current_app.logger.exception(
                "agreement_block_final_rejection_failed public_submission_id=%s",
                submission.submission_id,
            )
            flash("Nie udało się zakończyć procesu jako odrzuconego. Spróbuj ponownie.", "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))

        if not _complete_required_audit(db, submission, audit_marker):
            flash("Proces zakończono jako odrzucony, ale obowiązkowy audyt oczekuje na ponowienie.", "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        if send_notification:
            mail_result = current_app.extensions["services"].mail_dispatch_service.dispatch_decision_email(
                submission.submission_id,
                "rejected",
            )
            if mail_result.status not in {"sent", "queued"}:
                flash("Proces zakończono, ale powiadomienie e-mail nie zostało wysłane.", "warning")
        _finish_required_audit_continuation(db, submission, audit_marker)
        flash("Proces został zakończony jako odrzucony.", "success")
        return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))


def _stage_blocked_agreement_audit(event_type: str, submission, result, *, reason: str, permission: str, continuation: dict | None = None) -> dict:
    operation_key = submission.updated_at.isoformat() if submission.updated_at else ""
    return current_app.extensions["services"].audit_log_service.stage_pending(
        submission,
        event_type=event_type,
        submission_id=submission.submission_id,
        form_slug=submission.form_slug,
        old_value=result.previous_status,
        new_value=result.new_status,
        actor=str(g.admin_user.email or g.admin_user.role),
        metadata={
            "reason": reason,
            "original_block_reason": result.previous_block_reason,
            "actor_id": g.admin_user.id,
            "actor_role": g.admin_user.role,
        },
        required_permission=permission,
        continuation=continuation,
        operation_key=operation_key,
    )


def _stage_office_signed_agreement_audit(submission, result, *, send_notification: bool) -> dict:
    decision = result.decision_record
    if decision is None or decision.id is None:
        raise AuditPendingError("Brak trwałego identyfikatora decyzji podpisu urzędu.")
    return current_app.extensions["services"].audit_log_service.stage_pending(
        submission,
        event_type="OFFICE_SIGNED_AGREEMENT_REGISTERED",
        submission_id=submission.submission_id,
        form_slug=submission.form_slug,
        old_value=str(decision.previous_status or ""),
        new_value=str(result.final_status or result.decision_status or ""),
        actor=str(g.admin_user.email or g.admin_user.role),
        metadata={
            "decision_id": decision.id,
            "training_ids": list(result.training_ids or ()),
            "found_count": result.found_count,
        },
        required_permission="can_sign_office_agreement",
        continuation={
            "kind": "office_signed_agreement",
            "decision_id": decision.id,
            "training_ids": list(result.training_ids or ()),
            "send_notification": bool(send_notification),
        },
        operation_key=f"office-signed-agreement:{decision.id}",
    )


def _complete_required_audit(db, submission, marker: dict) -> bool:
    try:
        audit = current_app.extensions["services"].audit_log_service
        audit.write_pending(marker)
        if (marker.get("continuation") or {}).get("kind"):
            audit.mark_audit_complete(submission, str(marker.get("operation_id") or ""))
        else:
            audit.clear_pending(submission, str(marker.get("operation_id") or ""))
        db.commit()
        return True
    except Exception as exc:
        current_app.logger.exception(
            "required_audit_pending public_submission_id=%s error=%s",
            submission.submission_id,
            exc.__class__.__name__,
        )
        db.rollback()
        return False


def _finish_required_audit_continuation(db, submission, marker: dict) -> None:
    db.refresh(submission)
    current = pending_audit_state(submission)
    if current and str(current.get("operation_id") or "") == str(marker.get("operation_id") or ""):
        current_app.extensions["services"].audit_log_service.clear_pending(
            submission, str(marker.get("operation_id") or "")
        )
        db.commit()


def _resume_audited_workflow_continuation(db, form, submission, continuation: dict) -> None:
    services = current_app.extensions["services"]
    definition = _submission_form_config(db, form, submission)
    kind = str(continuation.get("kind") or "")
    actor_id = continuation.get("actor_id")

    if kind == "workflow_transition":
        row = services.submission_repository.get_by_id(submission.submission_id)
        if row:
            services.workflow_service.resume_audited_transition(row, definition, continuation)
        return

    if kind == "repeatable_item_decision":
        decision = db.get(RepeatableGroupItemDecision, int(continuation.get("decision_id") or 0))
        if decision is None or decision.submission_id != submission.id:
            raise LookupError("Nie znaleziono decyzji elementu wymaganej do kontynuacji.")
        group_key = str(continuation.get("group_key") or "")
        group = next(
            (
                item
                for item in services.decision_definition_service.repeatable_groups(submission)
                if item["key"] == group_key
            ),
            None,
        )
        services.workflow_service.dispatch_persisted_workflow_event(
            submission.submission_id, source="workflow_transition_submission"
        )
        services.mail_dispatch_service.dispatch_workflow_decision_event(
            db=db,
            form=form,
            submission=submission,
            decision=decision,
            actor_id=actor_id,
            group_config=(group or {}).get("config") or {},
        )
        db.commit()
        row = services.submission_repository.get_by_id(submission.submission_id)
        if row:
            services.workflow_service.run_automatic_steps(
                row, definition,
                replaces_audit_operation_id=str(continuation.get("_audit_operation_id") or ""),
            )
        return

    if kind != "officer_decision":
        return
    if continuation.get("explicit_workflow"):
        services.workflow_service.dispatch_persisted_workflow_event(
            submission.submission_id, source="workflow_transition_submission"
        )
        row = services.submission_repository.get_by_id(submission.submission_id)
        if row:
            services.workflow_service.run_automatic_steps(
                row, definition,
                replaces_audit_operation_id=str(continuation.get("_audit_operation_id") or ""),
            )
            db.refresh(submission)
        source_step = str(continuation.get("source_step") or "")
        source_config = next(
            (
                step
                for step in ((definition.get("workflow") or {}).get("steps") or [])
                if str(step.get("id") or "") == source_step
            ),
            {},
        )
        services.mail_dispatch_service.dispatch_workflow_decision_event(
            db=db,
            form=form,
            submission=submission,
            decision=None,
            actor_id=actor_id,
            step_config=source_config,
        )
        db.commit()
    elif continuation.get("accepted_after_correction"):
        services.mail_dispatch_service.dispatch_correction_accepted(submission.submission_id)


@bp.post("/submissions/<submission_id>/return-for-correction")
@login_required
def submission_return_for_correction(submission_id: str):
    payload = request.get_json(silent=True) if request.is_json else request.form
    payload = payload or {}
    reason = str(payload.get("reason") or "").strip()
    message_to_user = str(payload.get("message_to_user") or "").strip()
    clear_submission = _request_bool(payload, "clear_submission", default=False)
    send_email = _request_bool(payload, "send_email", default=True)

    with db_session_factory()() as db:
        submission = db.execute(
            select(FormSubmission).where(FormSubmission.submission_id == str(submission_id).strip())
        ).scalar_one_or_none()
        if submission is None:
            abort(404)
        form = db.execute(select(Form).where(Form.slug == submission.form_slug)).scalar_one_or_none()
        if form is None:
            abort(404)
        ensure_form_access(db, form.id, permission="can_return_for_correction")
        _require_email_permission(db, form, send_email)
        token_service = current_app.extensions["services"].access_token_service
        # SEC-021: with a database the correction mail issues its own hashed token.
        if not token_service.hashed_storage and not str(submission.access_token or "").strip():
            submission.access_token = token_service.generate_token()
        submission_form_config = _submission_form_config(db, form, submission)
        previous_step = str(submission.workflow_step or submission.workflow_stage or "")
        try:
            current_app.extensions["services"].audit_log_service.require_no_pending(submission)
            result = current_app.extensions["services"].submission_correction_service.return_for_correction(
                db,
                submission,
                form_config=submission_form_config,
                reason=reason,
                message_to_user=message_to_user,
                clear_submission=clear_submission,
                actor=g.admin_user,
                authorized=True,
            )
            current_app.extensions["services"].workflow_sla_service.transition(
                db,
                submission,
                previous_step=previous_step,
                new_step=str(submission.workflow_step or submission.workflow_stage or ""),
                form_config=submission_form_config,
            )
            audit_marker = current_app.extensions["services"].audit_log_service.stage_pending(
                submission,
                event_type="RETURNED_FOR_CORRECTION",
                submission_id=submission.submission_id,
                form_slug=submission.form_slug,
                old_value=result.previous_status,
                new_value=result.new_status,
                actor=str(g.admin_user.email or g.admin_user.role),
                metadata={
                    "reason": reason,
                    "message_to_user": message_to_user,
                    "cleared": result.cleared,
                    "superseded_files": result.superseded_files,
                },
                required_permission="can_return_for_correction",
                continuation={
                    "kind": "returned_for_correction",
                    "send_email": send_email,
                    "recipient": result.recipient_email,
                    "reason": reason,
                    "message_to_user": message_to_user,
                    "cleared": result.cleared,
                },
                operation_key=(
                    submission.correction_requested_at.isoformat()
                    if submission.correction_requested_at
                    else ""
                ),
            )
            db.commit()
        except (AuditPendingError, SubmissionCorrectionError, PermissionError) as exc:
            db.rollback()
            if request.is_json:
                return {"ok": False, "error": str(exc)}, 400
            flash(str(exc), "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        except SQLAlchemyError:
            db.rollback()
            current_app.logger.exception(
                "submission_return_for_correction_failed public_submission_id=%s",
                submission.submission_id,
            )
            if request.is_json:
                return {"ok": False, "error": "Nie udało się wysłać zgłoszenia do poprawy."}, 500
            flash("Nie udało się wysłać zgłoszenia do poprawy. Spróbuj ponownie.", "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))

        current_app.logger.info(
            "submission_returned_for_correction public_submission_id=%s internal_submission_id=%s "
            "previous_status=%s new_status=%s cleared=%s superseded_files=%s email_requested=%s",
            submission.submission_id,
            submission.id,
            result.previous_status,
            result.new_status,
            result.cleared,
            result.superseded_files,
            send_email,
        )
        if not _complete_required_audit(db, submission, audit_marker):
            if request.is_json:
                return {
                    "ok": False,
                    "operation_committed": True,
                    "audit_pending": True,
                    "submission_id": submission.submission_id,
                }, 503
            flash(
                "Zgłoszenie wysłano do poprawy, ale obowiązkowy audyt oczekuje na ponowienie.",
                "error",
            )
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        mail_status = "not_requested"
        mail_result = None
        if send_email:
            if not result.recipient_email:
                mail_status = "skipped_no_recipient"
            else:
                try:
                    mail_result = current_app.extensions["services"].mail_dispatch_service.dispatch_returned_for_correction(
                        submission.submission_id,
                        reason=reason,
                        message_to_user=message_to_user,
                        cleared=result.cleared,
                        recipient=result.recipient_email,
                        operation_id=str(audit_marker.get("operation_id") or ""),
                    )
                    mail_status = mail_result.status
                except Exception as exc:
                    mail_status = "failed"
                    current_app.logger.exception(
                        "returned_for_correction_mail_failed public_submission_id=%s error=%s",
                        submission.submission_id,
                        exc.__class__.__name__,
                    )

        if (mail_status in {"not_requested", "skipped_no_recipient", "sent", "queued"}
                or (mail_result is not None and mail_result.skipped_by_policy)):
            _finish_required_audit_continuation(db, submission, audit_marker)

        if request.is_json:
            return {
                "ok": True,
                "submission_id": submission.submission_id,
                "previous_status": result.previous_status,
                "process_status": result.new_status,
                "cleared": result.cleared,
                "superseded_files": result.superseded_files,
                "mail_status": mail_status,
            }
        if send_email and mail_status not in {"sent", "queued"} and not (mail_result and mail_result.skipped_by_policy):
            flash("Zgłoszenie wysłano do poprawy, ale wiadomość e-mail nie została wysłana.", "warning")
        flash("Zgłoszenie zostało wysłane do ponownego uzupełnienia.", "success")
        return redirect(_safe_next_target() or url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))


def _request_bool(payload, key: str, *, default: bool) -> bool:
    if key not in payload:
        return default if request.is_json else False
    value = payload.get(key)
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "tak", "yes", "on"}


def _send_stage_rollback_email(db, form, submission, reason: str, target_status: str):
    template = current_app.extensions["services"].mail_dispatch_service.resolve_system_template(
        db, event_type="stage_rollback", form=form)

    footer = db.execute(
        select(MailFooter)
        .where(
            MailFooter.is_active.is_(True),
            (MailFooter.form_id == form.id) | (MailFooter.form_id.is_(None)),
        )
        .order_by(MailFooter.form_id.desc(), MailFooter.is_default.desc(), MailFooter.id.desc())
    ).scalars().first()
    instruction = build_process_instruction_view(
        target_status,
        instruction_config=form.user_instruction_config,
        legacy_description=form.user_instruction,
    )
    next_action = str(instruction.get("next_action") or "").strip()
    if not next_action:
        from services.system_mail_registry import load_default_template
        next_action = load_default_template("stage_rollback").context_defaults["rollback_next_action"]
    services = current_app.extensions["services"]
    files = services.submission_document_service.list_documents(submission.submission_id)
    return services.mail_dispatch_service.dispatch_to_submission(
        db=db,
        form=form,
        submission=submission,
        template=template,
        footer=footer,
        to_email=submission.email,
        subject_template=template.subject,
        event_type="stage_rollback",
        system_mail=True,
        sent_by_id=g.admin_user.id,
        files=files,
        context_builders={
            "documents_to_sign_url_builder": lambda item: url_for(
                "documents.documents_to_sign",
                submission_id=item.submission_id,
                token=participant_link_token(item, purpose='mail'),
                _external=True,
            ),
            "document_url_builder": lambda item, filename: services.document_service.build_download_url(
                {"form_slug": item.form_slug, "submission_id": item.submission_id, "access_token": participant_link_token(item, purpose='mail')},
                filename,
            ),
        },
        extra_context={
            "rollback_reason": reason,
            "rollback_reason_text": reason,
            "rollback_status": target_status,
            "rollback_status_label": admin_status_label(target_status, form),
            "rollback_next_action": next_action,
            "rollback_next_action_text": next_action,
        },
    )


def _notify_beneficiary_agreement_decision(
    db, form, submission, decision_result, *, force_resend: bool = False
) -> None:
    decision_record = decision_result.decision_record

    if not str(submission.email or "").strip():
        flash("Decyzję zapisano, ale użytkownik nie ma adresu e-mail.", "warning")
        return

    confirmed = (
        decision_result.decision_status
        == ProcessStatus.AGREEMENT_SIGNED_BY_OFFICE.value
    )

    template_type = (
        "agreement_signed_by_office"
        if confirmed
        else "agreement_rejected_by_office"
    )

    template = current_app.extensions["services"].mail_dispatch_service.resolve_system_template(
        db, event_type=template_type, form=form)

    footer = db.execute(
        select(MailFooter)
        .where(
            MailFooter.is_active.is_(True),
            (MailFooter.form_id == form.id) | (MailFooter.form_id.is_(None)),
        )
        .order_by(
            MailFooter.form_id.desc(),
            MailFooter.is_default.desc(),
            MailFooter.id.desc(),
        )
    ).scalars().first()

    services = current_app.extensions["services"]

    files = services.submission_document_service.list_documents(
        submission.submission_id
    )

    final_records = []
    attachments = []

    training_ids = {
        str(item)
        for item in (getattr(decision_result, "training_ids", ()) or ())
        if str(item).strip()
    }

    if confirmed:
        final_records = db.execute(
            select(SubmissionFile).where(
                SubmissionFile.submission_id == submission.id,
                SubmissionFile.document_type == "agreement_signed_by_office",
            )
        ).scalars().all()

        if training_ids:
            final_records = [
                item
                for item in final_records
                if str(getattr(item, "training_key", "") or "") in training_ids
            ]

        if not force_resend:
            final_records = [
                item
                for item in final_records
                if not bool(
                    (item.signature_validation_result or {}).get(
                        "office_signed_email_sent"
                    )
                )
            ]

        if not final_records:
            if training_ids:
                flash(
                    "Wiadomość dla tej finalnej umowy została już wysłana "
                    "albo nie znaleziono finalnego pliku.",
                    "info",
                )
            else:
                flash(
                    "Nie znaleziono finalnej umowy podpisanej przez urząd. "
                    "Mail nie został wysłany.",
                    "warning",
                )
            return

        final_names = {
            str(
                getattr(item, "filename", "")
                or getattr(item, "original_filename", "")
                or ""
            )
            for item in final_records
        }

        files = [
            item
            for item in files
            if str(item.get("document_type") or "") == "agreement_signed_by_office"
            and str(item.get("filename") or "") in final_names
        ]

        if not files:
            files = [
                {
                    "filename": (
                        getattr(item, "filename", "")
                        or getattr(item, "original_filename", "")
                    ),
                    "document_type": item.document_type,
                    "training_key": getattr(item, "training_key", ""),
                    "signed": True,
                }
                for item in final_records
            ]

        storage = (
            getattr(services, "storage", None)
            or getattr(services, "nextcloud_storage", None)
        )

        if storage is None:
            flash(
                "Brak skonfigurowanego storage. "
                "Mail z załącznikiem nie został wysłany.",
                "warning",
            )
            return

        for item in final_records:
            storage_path = (
                getattr(item, "storage_path", "")
                or getattr(item, "path", "")
                or getattr(item, "file_path", "")
                or ""
            )

            filename = (
                getattr(item, "original_filename", "")
                or getattr(item, "filename", "")
                or "umowa-podpisana-przez-urzad.pdf"
            )

            if not storage_path:
                current_app.logger.warning(
                    "office_signed_agreement_attachment_missing_path "
                    "submission_id=%s file_id=%s",
                    submission.id,
                    item.id,
                )
                continue

            try:
                content = storage.read_bytes(storage_path)
            except Exception as exc:
                current_app.logger.exception(
                    "office_signed_agreement_attachment_read_failed "
                    "submission_id=%s file_id=%s path=%s error=%s",
                    submission.id,
                    item.id,
                    storage_path,
                    exc,
                )
                continue

            attachments.append(
                {
                    "filename": filename,
                    "content": content,
                    "content_type": (
                        getattr(item, "mime_type", None) or "application/pdf"
                    ),
                }
            )

        if not attachments:
            flash(
                "Nie udało się pobrać finalnej umowy podpisanej przez urząd "
                "jako załącznika. Mail nie został wysłany.",
                "warning",
            )
            return

    signed_filename = str(
        (
            getattr(final_records[0], "original_filename", "")
            or getattr(final_records[0], "filename", "")
        )
        if final_records
        else ""
    ).strip()

    signed_link = ""

    if signed_filename:
        signed_link = services.document_service.build_download_url(
            {
                "form_slug": submission.form_slug,
                "submission_id": submission.submission_id,
                "access_token": participant_link_token(submission, purpose='mail'),
            },
            signed_filename,
        )

    mail_result = services.mail_dispatch_service.dispatch_to_submission(
    db=db,
    form=form,
    submission=submission,
    template=template,
    footer=footer,
    to_email=submission.email,
    subject_template=template.subject,
    event_type=("agreement_signed_by_office" if confirmed else "agreement_rejected_by_office"),
    system_mail=True,
    sent_by_id=g.admin_user.id,
    files=files,
    attachments=attachments,
    context_builders={
        "document_url_builder": lambda item, filename: services.document_service.build_download_url(
            {
                "form_slug": item.form_slug,
                "submission_id": item.submission_id,
                "access_token": participant_link_token(item, purpose='mail'),
            },
            filename,
        ),
    },
    extra_context={
        "agreement_decision_reason": decision_record.justification or "",
        "agreement_decision_reason_text": decision_record.justification or "",
        "signed_agreement_download_link": signed_link,
        "signed_agreement_filename": signed_filename,
        "agreement_number": _get_primary_agreement_number(submission),
        "agreement_signed_by_office_at": decision_record.decided_at.isoformat() if decision_record.decided_at else "",
    },
    at_most_once_key=f"office-agreement-mail:{decision_record.id}",
)

    decision_record.email_sent = bool(decision_record.email_sent or mail_result.sent)
    decision_record.email_log_id = getattr(mail_result.log, "id", None) or decision_record.email_log_id

    if confirmed and mail_result.sent:
        submission.office_agreement_signed_email_sent = "Tak"
        submission.office_agreement_signed_email_sent_for = (
            "agreement_signed_by_office"
        )

        sent_at = datetime.now(timezone.utc).isoformat()

        for item in final_records:
            metadata = dict(item.signature_validation_result or {})
            metadata.update(
                office_signed_email_sent=True,
                office_signed_email_sent_at=sent_at,
                office_signed_email_log_id=getattr(mail_result.log, "id", None),
            )
            item.signature_validation_result = metadata

    db.commit()

    if not mail_result.sent and not mail_result.skipped_by_policy:
        flash(
            "Decyzję zapisano, ale e-mail nie został wysłany: "
            + (mail_result.error_message or "brak szczegółów błędu"),
            "warning",
        )

@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/decision")
@login_required
def submission_decision_update(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        submission = db.scalar(select(FormSubmission).where(FormSubmission.id == submission_pk).with_for_update()) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        checklist_service = current_app.extensions["services"].verification_checklist_service
        if not checklist_service.can_make_decision(db, g.admin_user, form):
            abort(403)
        try:
            result = save_officer_decision(db, form, submission, request.form.get("officer_decision", ""), request.form.get("officer_decision_reason", ""),
                conditional_deadline=request.form.get("conditional_deadline", "") if request.form.get("conditional_approval") == "1" else "",
                conditional_requested=request.form.get("conditional_approval") == "1")
        except (WorkflowTransitionError, DecisionDefinitionError) as exc:
            db.rollback()
            current_app.logger.warning(
                "officer_decision_rejected",
                exc_info=True,
                extra={"event": "officer_decision_rejected", "operation": "officer_decision",
                       "submission_pk": submission_pk, "form_id": form_id,
                       "exception_type": type(exc).__name__},
            )
            flash("Nie udało się przejść do kolejnego etapu workflow. Decyzja nie została zapisana.", "error")
            return redirect(_safe_next_target() or url_for("admin.submissions_list", form_id=form_id))
        except SQLAlchemyError as exc:
            db.rollback()
            current_app.logger.error(
                "officer_decision_database_failed frames=%s", _decision_error_frames(exc),
                extra={"event": "officer_decision_database_failed", "operation": "officer_decision",
                       "submission_pk": submission_pk, "form_id": form_id,
                       "exception_type": type(exc).__name__},
            )
            flash("Nie udało się zapisać decyzji. Sprawdź stan bazy danych.", "error")
            return redirect(_safe_next_target() or url_for("admin.submissions_list", form_id=form_id))
        if result.get("checklist_errors"):
            for error in result["checklist_errors"]:
                flash(error, "error")
            return redirect(_safe_next_target() or url_for("admin.submissions_list", form_id=form_id))
        if result["invalid_stage"]:
            flash("Decyzja o wniosku jest dostępna tylko na etapie jego weryfikacji.", "error")
            return redirect(_safe_next_target() or url_for("admin.submissions_list", form_id=form_id))
        if result["missing_reason"]:
            flash("Podaj powod odrzucenia albo skierowania wniosku do poprawy.", "error")
            return redirect(_safe_next_target() or url_for("admin.submissions_list", form_id=form_id))
        if result.get("audit_pending"):
            flash(
                "Decyzja została zapisana, ale obowiązkowy audyt oczekuje na ponowienie.",
                "error",
            )
            return redirect(
                _safe_next_target()
                or url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id)
            )
        if result.get("automatic_warning"):
            flash("Decyzja została zapisana, ale automatyczny etap workflow wymaga ponowienia lub interwencji.", "warning")
        if result.get("mail_warning"):
            flash("Decyzja została zapisana, ale nie udało się wysłać powiadomienia.", "warning")
        flash("Decyzja urzednika zostala zapisana.", "success")
    return redirect(_safe_next_target() or url_for("admin.submissions_list", form_id=form_id))


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/complete-action")
@login_required
def workflow_complete_action(form_id: int, submission_pk: int):
    from services.workflow_service import WorkflowTransitionError
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_make_decision")
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        services = current_app.extensions["services"]
        definition = _submission_form_config(db, form, submission)
        row = services.submission_repository.get_by_id(submission.submission_id)
        try:
            services.workflow_service.complete_officer_action(row, definition, request.form.get("workflow_step"), actor=str(g.admin_user.email))
        except WorkflowTransitionError as exc:
            flash(str(exc), "error")
    return redirect(url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk))


@bp.route("/forms/<int:form_id>/submissions/<int:submission_pk>/document-step/<step_id>", methods=["GET", "POST"])
@login_required
def office_document_step(form_id, submission_pk, step_id):
    from io import BytesIO
    from flask import send_file
    services = current_app.extensions["services"]
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_make_decision")
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        definition = _submission_form_config(db, form, submission)
        row = services.submission_repository.get_by_id(submission.submission_id)
    try:
        if request.method == "GET":
            filename = request.args.get("filename", "")
            content = services.document_service.document_workflow.download(row, definition, step_id, filename, signer="office")
            response = send_file(BytesIO(content), mimetype="application/pdf", as_attachment=True, download_name=filename)
            response.headers["Cache-Control"] = "private, no-store"
            return response
        result = services.document_service.document_workflow.upload(row, definition, step_id, request.files.get("document_pdf"),
            signer="office", instance=request.form.get("instance", ""), document_id=request.form.get("document_id", ""),
            actor={"id": g.admin_user.id, "email": g.admin_user.email})
        if result.get("pending_review"):
            flash("Plik zapisano. Sprawdź go i zdecyduj w sekcji „Dokumenty do sprawdzenia”.", "warning")
        else:
            flash(f"{result['message']} Dokument przyjęto." if result["is_valid"] else result["message"], "success" if result["is_valid"] else "error")
    except ValueError as exc:
        if request.method == "GET":
            abort(404)
        flash(str(exc), "error")
    except Exception:
        current_app.logger.exception("Błąd obsługi podpisu urzędu w etapie dokumentowym")
        flash("Nie udało się zakończyć obsługi dokumentu. Spróbuj ponownie.", "error")
    return redirect(url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk))


def _signature_review_target(db, form_id: int, submission_pk: int):
    form = ensure_form_access(db, form_id, permission="can_make_decision")
    ensure_form_access(db, form_id, permission="can_view_sensitive_data")
    submission = db.get(FormSubmission, submission_pk) or abort(404)
    if submission.form_slug != form.slug:
        abort(404)
    return submission


@bp.get("/forms/<int:form_id>/submissions/<int:submission_pk>/signature-reviews/<int:file_id>/file")
@login_required
def signature_review_file(form_id: int, submission_pk: int, file_id: int):
    from io import BytesIO
    from flask import send_file

    with db_session_factory()() as db:
        submission = _signature_review_target(db, form_id, submission_pk)
        file = db.get(SubmissionFile, file_id)
        if file is None or file.submission_id != submission.id or not is_pending(file):
            abort(404)
        storage_path, filename = file.storage_path, file.filename
    try:
        content = current_app.extensions["services"].storage.read_bytes(storage_path)
    except Exception:
        current_app.logger.warning("signature_review_file_unavailable file_id=%s", file_id)
        abort(404)
    response = send_file(BytesIO(content), mimetype="application/pdf", as_attachment=True, download_name=filename)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/signature-reviews/<int:file_id>")
@login_required
def signature_review_decide(form_id: int, submission_pk: int, file_id: int):
    from routes.documents import accept_reviewed_document

    decision = request.form.get("decision", "")
    if decision not in {"confirm", "reject"}:
        abort(400)
    services = current_app.extensions["services"]
    detail_url = url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk)
    with db_session_factory()() as db:
        submission = _signature_review_target(db, form_id, submission_pk)
        try:
            services.audit_log_service.require_no_pending(submission)
        except AuditPendingError as exc:
            flash(str(exc), "error")
            return redirect(detail_url)
        form = db.get(Form, form_id)
        definition = _submission_form_config(db, form, submission)

    def reopen(row, file, reason):
        if file["signature_validation_result"]["manual_review"]["flow"] == "workflow":
            services.document_service.document_workflow.reopen_after_signature_review(row, definition, file, reason)

    try:
        SignatureReviewService(
            services.submission_repository, services.storage, services.audit_log_service,
        ).decide(
            submission_pk, file_id, confirm=decision == "confirm", reason=request.form.get("reason", ""),
            actor={"id": g.admin_user.id, "email": g.admin_user.email},
            accept=accept_reviewed_document, reopen=reopen,
        )
        flash("Dokument przyjęto." if decision == "confirm"
              else "Dokument odrzucono. Trzeba go przesłać ponownie.", "success")
    except LookupError:
        abort(404)
    except ValueError as exc:
        flash(str(exc), "error")
    except Exception:
        current_app.logger.exception("signature_review_failed file_id=%s", file_id)
        flash("Nie udało się zapisać decyzji o dokumencie. Spróbuj ponownie.", "error")
    return redirect(detail_url)


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/repeatable/<group_key>/<item_id>/decision")
@login_required
def repeatable_item_decision_update(form_id: int, submission_pk: int, group_key: str, item_id: str):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_make_decision")
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        try:
            services = current_app.extensions["services"]
            decision_service = services.decision_definition_service
            decision = decision_service.decide_item(
                db, submission, group_key=group_key, item_id=item_id,
                decision_code=request.form.get("decision_code", ""),
                comment=request.form.get("comment", ""), actor=g.admin_user,
            )
            db.flush()
            group = next((item for item in decision_service.repeatable_groups(submission) if item["key"] == group_key), None)
            audit_marker = None
            completion = decision_service.completion_state(db, submission, group_key)
            if getattr(decision, "was_created", False) and completion.get("complete") and completion.get("target_step"):
                target_step = str(completion["target_step"])
                definition = (submission.form_version.definition_json if submission.form_version else {}) or {}
                target_config = next((step for step in (definition.get("workflow") or {}).get("steps") or [] if str(step.get("id") or "") == target_step), {})
                services.workflow_service.transition_submission(
                    submission,
                    str(target_config.get("status") or target_step.upper()),
                    actor=str(g.admin_user.email or "admin"),
                    reason=f"item_decision_completion:ALL:{completion.get('aggregate')}",
                    target_step=target_step,
                    audit_operation_key=f"repeatable-item-decision:{decision.id}:{target_step}",
                    audit_permission="can_make_decision",
                    audit_continuation={
                        "kind": "repeatable_item_decision",
                        "decision_id": decision.id,
                        "group_key": group_key,
                        "actor_id": g.admin_user.id,
                    },
                )
                audit_marker = pending_audit_state(submission)
            db.commit()
            if audit_marker and not _complete_required_audit(db, submission, audit_marker):
                flash(
                    "Decyzję zapisano, ale obowiązkowy audyt oczekuje na ponowienie.",
                    "error",
                )
                return redirect(
                    url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk)
                    + "#repeatable-decisions"
                )
            if audit_marker:
                services.workflow_service.dispatch_persisted_workflow_event(
                    submission.submission_id, source="workflow_transition_submission"
                )
            services.mail_dispatch_service.dispatch_workflow_decision_event(
                db=db, form=form, submission=submission, decision=decision,
                actor_id=g.admin_user.id, group_config=(group or {}).get("config") or {},
            )
            db.commit()
            definition = (submission.form_version.definition_json if submission.form_version else {}) or {}
            row = services.submission_repository.get_by_id(submission.submission_id)
            if row:
                services.workflow_service.run_automatic_steps(
                    row, definition,
                    replaces_audit_operation_id=str((audit_marker or {}).get("operation_id") or ""),
                )
                db.refresh(submission)
            if audit_marker:
                _finish_required_audit_continuation(db, submission, audit_marker)
            flash("Zapisano decyzję dla elementu grupy.", "success")
        except DecisionDefinitionError as exc:
            db.rollback()
            flash(str(exc), "error")
    return redirect(url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk) + "#repeatable-decisions")


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/repeatable/<group_key>/<item_id>/email")
@login_required
def repeatable_item_decision_email(form_id: int, submission_pk: int, group_key: str, item_id: str):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_send_email")
        if not has_permission(db, "can_view_sensitive_data", form=form):
            abort(403)
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        decision = db.get(RepeatableGroupItemDecision, parse_int(request.form.get("decision_id"))) or abort(404)
        if decision.submission_id != submission.id or decision.group_key != group_key or decision.item_id != item_id:
            abort(404)
        participant = dict(decision.participant_snapshot_json or {})
        recipient = str(participant.get("email") or "").strip()
        if not recipient:
            flash("Snapshot decyzji nie zawiera adresu e-mail odbiorcy.", "error")
            return redirect(url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk) + "#repeatable-decisions")
        dispatch = current_app.extensions["services"].mail_dispatch_service
        template = dispatch.select_template(list(form.mail_templates), submission, "repeatable_item_decision")
        result = dispatch.dispatch_to_submission(
            db=db, form=form, submission=submission, template=template,
            to_email=recipient, event_type="repeatable_item_decision", sent_by_id=g.admin_user.id,
             extra_context={"participant": participant, "decision_code": decision.decision_code, "decision_label": decision.decision_label,
                           "decision_comment": decision.comment, "repeatable_group_key": group_key,
                           "repeatable_item_id": item_id},
            record_uuid=item_id, group_key=group_key, participant_snapshot=participant,
            item_decision_id=decision.id, event_id=f"item_decision:{decision.id}", force_send=True,
        )
        if result.log:
            result.log.repeatable_group_key = group_key
            result.log.repeatable_item_id = item_id
            result.log.item_decision_id = decision.id
        db.commit()
        flash("Wiadomość została wysłana." if result.sent else f"Wiadomość nie została wysłana: {result.error_message}", "success" if result.sent else "error")
    return redirect(url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk) + "#repeatable-decisions")


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/beneficiary-agreement-decision")
@login_required
def beneficiary_agreement_decision_update(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_manage_documents")
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        send_notification = request.form.get("send_notification") == "on"
        _require_email_permission(db, form, send_notification)
        try:
            result = current_app.extensions["services"].beneficiary_agreement_service.decide(
                db,
                submission,
                decision=request.form.get("agreement_decision", ""),
                reason=request.form.get("agreement_decision_reason", ""),
                actor=g.admin_user,
                email_requested=send_notification,
                authorized=True,
            )
            db.commit()
        except BeneficiaryAgreementDecisionError as exc:
            db.rollback()
            flash(str(exc), "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))

        current_app.logger.info(
            "beneficiary_agreement_decision public_submission_id=%s internal_submission_id=%s "
            "previous_status=%s decision_status=%s final_status=%s actor_role=%s",
            submission.submission_id,
            submission.id,
            result.previous_status,
            result.decision_status,
            result.final_status,
            g.admin_user.role,
        )
        if send_notification:
            _notify_beneficiary_agreement_decision(db, form, submission, result)
        flash("Potwierdzenie podpisania umowy przez urząd zostało zapisane.", "success")
        return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/check-office-signed-agreement")
@login_required
def check_office_signed_agreement(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_sign_office_agreement")
        _require_email_permission(db, form, request.form.get("send_notification") == "on")
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        try:
            current_app.extensions["services"].audit_log_service.require_no_pending(submission)
            result = current_app.extensions["services"].office_signed_agreement_service.check(
                db, form, submission, actor=g.admin_user,
                training_key=request.form.get("training_key") or None,
                email_requested=request.form.get("send_notification") == "on",
            )
            audit_marker = (
                _stage_office_signed_agreement_audit(
                    submission,
                    result,
                    send_notification=request.form.get("send_notification") == "on",
                )
                if result.found
                else None
            )
        except (AuditPendingError, OfficeSignedAgreementError) as exc:
            db.rollback()
            flash(str(exc), "error")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        if not result.found:
            if result.held_filenames:
                db.commit()
            details = f" Oczekiwane nazwy: {', '.join(result.expected_filenames)}. Folder: {result.folder}."
            flash(result.message + details, "warning" if result.missing_filenames or result.errors else "info")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        db.commit()
        if audit_marker and not _complete_required_audit(db, submission, audit_marker):
            flash(
                "Finalną umowę zapisano, ale obowiązkowy audyt oczekuje na ponowienie.",
                "error",
            )
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        if request.form.get("send_notification") == "on":
            _notify_beneficiary_agreement_decision(db, form, submission, result)
        if audit_marker:
            _finish_required_audit_continuation(db, submission, audit_marker)
        flash(result.message, "success")
        return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))


@bp.post("/forms/<int:form_id>/submissions/check-office-signed-agreements")
@login_required
def check_office_signed_agreements_bulk(form_id: int):
    checked_submissions = found = missing = already = checked_agreements = 0
    errors = []
    notifications = []
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_sign_office_agreement")
        _require_email_permission(db, form, request.form.get("send_notification") == "on")
        public_ids = list(dict.fromkeys(request.form.getlist("submission_ids")))
        submissions = db.execute(
            select(FormSubmission).where(
                FormSubmission.form_slug == form.slug,
                FormSubmission.submission_id.in_(public_ids),
            )
        ).scalars().all() if public_ids else []
        for submission in submissions:
            checked_submissions += 1
            try:
                current_app.extensions["services"].audit_log_service.require_no_pending(submission)
                result = current_app.extensions["services"].office_signed_agreement_service.check(
                    db,
                    form,
                    submission,
                    actor=g.admin_user,
                    email_requested=request.form.get("send_notification") == "on",
                )
                audit_marker = (
                    _stage_office_signed_agreement_audit(
                        submission,
                        result,
                        send_notification=request.form.get("send_notification") == "on",
                    )
                    if result.found
                    else None
                )
                if result.held_filenames and not audit_marker:
                    db.commit()
                if audit_marker:
                    db.commit()
                    if not _complete_required_audit(db, submission, audit_marker):
                        errors.append(
                            f"{submission.submission_id}: obowiązkowy audyt oczekuje na ponowienie"
                        )
                        continue
            except (AuditPendingError, OfficeSignedAgreementError) as exc:
                db.rollback()
                errors.append(f"{submission.submission_id}: {exc}")
                continue
            checked_agreements += result.checked_count
            found += result.found_count
            missing += len(result.missing_filenames)
            already += len(result.already_confirmed)
            errors.extend(f"{submission.submission_id}: {error}" for error in result.errors)
            if result.found:
                notifications.append((submission, result))
        db.commit()
        if request.form.get("send_notification") == "on":
            for submission, result in notifications:
                _notify_beneficiary_agreement_decision(db, form, submission, result)
        for submission, result in notifications:
            marker = pending_audit_state(submission)
            if marker.get("audit_complete"):
                _finish_required_audit_continuation(db, submission, marker)
    flash(
        f"Sprawdzono zgłoszenia: {checked_submissions}; umowy: {checked_agreements}; "
        f"znalezione: {found}; brakujące: {missing}; już zatwierdzone: {already}; błędy: {len(errors)}.",
        "success" if found and not errors else "warning" if missing or errors else "info",
    )
    for error in errors[:10]:
        flash(error, "warning")
    return redirect(_safe_next_target() or url_for("admin.submissions_list", form_id=form_id))


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/send-office-signed-agreements")
@login_required
def send_office_signed_agreements(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_send_email")
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        training_key = str(request.form.get("training_key") or "").strip()
        query = select(SubmissionFile).where(
            SubmissionFile.submission_id == submission.id,
            SubmissionFile.document_type == "agreement_signed_by_office",
        )
        final_files = db.execute(query).scalars().all()
        if training_key:
            final_files = [item for item in final_files if str(item.training_key or "") == training_key]
        if not final_files:
            flash("Nie znaleziono finalnej umowy podpisanej przez urząd.", "warning")
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        now = datetime.now(timezone.utc)
        decision = SubmissionDecision(
            submission_id=submission.id,
            public_submission_id=submission.submission_id,
            form_slug=submission.form_slug,
            decision="office_agreement_email_resend",
            justification="Administrator świadomie zlecił ponowną wysyłkę finalnej umowy.",
            officer_id=g.admin_user.id,
            officer_email=g.admin_user.email,
            previous_status=submission.process_status,
            target_status=submission.process_status,
            email_requested=True,
            email_sent=False,
            decided_at=now,
        )
        db.add(decision)
        db.flush()
        result = type("OfficeMailResult", (), {
            "decision_record": decision,
            "decision_status": ProcessStatus.AGREEMENT_SIGNED_BY_OFFICE.value,
            "training_ids": tuple(str(item.training_key or "") for item in final_files),
        })()
        db.commit()
        _notify_beneficiary_agreement_decision(db, form, submission, result, force_resend=True)
        if decision.email_sent:
            flash("Finalne umowy zostały ponownie wysłane do uczestnika.", "success")
    return redirect(url_for("admin.submission_detail", form_id=form_id, submission_pk=submission_pk))


@bp.post("/forms/<int:form_id>/submissions/decisions")
@login_required
def submissions_decisions_update(form_id: int):
    saved_count = 0
    skipped_count = 0
    missing_reason_count = 0
    invalid_stage_count = 0
    checklist_errors = []
    workflow_errors = 0
    database_errors = 0
    automatic_warnings = 0
    mail_warnings = 0
    audit_pending_count = 0
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        if not current_app.extensions["services"].verification_checklist_service.can_make_decision(db, g.admin_user, form):
            abort(403)
        raw_ids = request.form.getlist("submission_row_ids")
        submission_ids = list(dict.fromkeys(int(item) for item in raw_ids if str(item).isdigit()))
        for submission_pk in submission_ids:
            submission = db.scalar(select(FormSubmission).where(
                FormSubmission.id == submission_pk, FormSubmission.form_slug == form.slug,
            ).with_for_update())
            if submission is None:
                continue
            decision = request.form.get(f"officer_decision_{submission.id}", "")
            if not decision:
                skipped_count += 1
                continue
            reason = request.form.get(f"officer_decision_reason_{submission.id}", "")
            submission_log_context = {
                "submission_id": submission.submission_id,
                "submission_pk": submission.id,
                "form_id": form_id,
                "previous_step": submission.workflow_step or "",
                "decision_code": decision,
            }
            try:
                result = save_officer_decision(db, form, submission, decision, reason)
            except (WorkflowTransitionError, DecisionDefinitionError) as exc:
                db.rollback()
                workflow_errors += 1
                current_app.logger.warning(
                    "officer_decision_rejected",
                    exc_info=True,
                    extra={"event": "officer_decision_rejected", "operation": "officer_decision",
                           "exception_type": type(exc).__name__, **submission_log_context},
                )
                continue
            except SQLAlchemyError as exc:
                db.rollback()
                database_errors += 1
                current_app.logger.error(
                    "officer_decision_database_failed frames=%s", _decision_error_frames(exc),
                    extra={"event": "officer_decision_database_failed", "operation": "officer_decision",
                           "exception_type": type(exc).__name__, **submission_log_context},
                )
                continue
            if result.get("checklist_errors"):
                checklist_errors.extend(f"{submission.submission_id}: {error}" for error in result["checklist_errors"])
                continue
            if result["invalid_stage"]:
                invalid_stage_count += 1
                continue
            if result["missing_reason"]:
                missing_reason_count += 1
                continue
            if result["skipped"]:
                skipped_count += 1
                continue
            saved_count += 1
            audit_pending_count += bool(result.get("audit_pending"))
            automatic_warnings += bool(result.get("automatic_warning"))
            mail_warnings += bool(result.get("mail_warning"))
        if missing_reason_count:
            flash(f"Pominieto {missing_reason_count} decyzji: podaj powod odrzucenia albo poprawy.", "error")
        if invalid_stage_count:
            flash(f"Pominieto {invalid_stage_count} decyzji: etap weryfikacji wniosku jest juz zakonczony.", "warning")
        for error in checklist_errors[:10]:
            flash(error, "error")
        if workflow_errors:
            flash(f"Nie zapisano {workflow_errors} decyzji: nie udało się przejść do kolejnego etapu workflow.", "error")
        if database_errors:
            flash(f"Nie zapisano {database_errors} decyzji: błąd zapisu danych.", "error")
        if automatic_warnings:
            flash(f"Zapisano {automatic_warnings} decyzji, ale automatyczny etap workflow wymaga ponowienia lub interwencji.", "warning")
        if mail_warnings:
            flash(f"Zapisano {mail_warnings} decyzji, ale nie udało się wysłać powiadomienia.", "warning")
        if audit_pending_count:
            flash(
                f"Zapisano {audit_pending_count} decyzji, których obowiązkowy audyt oczekuje na ponowienie.",
                "error",
            )
        flash(f"Zapisano decyzje: {saved_count}. Bez zmian: {skipped_count}.", "success" if saved_count else "warning")
    return redirect(_safe_next_target() or url_for("admin.submissions_list", form_id=form_id))


@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/archive", endpoint="submission_archive")
@bp.post("/forms/<int:form_id>/submissions/delete-selected")
@login_required
def submissions_delete_selected(form_id: int, submission_pk: int | None = None):
    raw_ids = [str(submission_pk)] if submission_pk is not None else request.form.getlist("submission_pk_ids")
    submission_ids = list(dict.fromkeys(int(item) for item in raw_ids if str(item).isdigit()))
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        if not submission_ids:
            flash("Zaznacz co najmniej jedno zgłoszenie.", "error")
            return redirect(_safe_next_target() or url_for("admin.submissions_list", form_id=form_id))
        submissions = db.execute(
            select(FormSubmission).where(FormSubmission.id.in_(submission_ids), FormSubmission.form_slug == form.slug)
            .execution_options(include_deleted_submissions=True).with_for_update()
        ).scalars().all()
        missing_count = len(submission_ids) - len(submissions)
        if not submissions:
            flash("Nie znaleziono zgłoszeń do archiwizacji albo nie masz uprawnień.", "error")
            return redirect(_safe_next_target() or url_for("admin.submissions_list", form_id=form_id))
        try:
            archived_count = archive_submissions_transactionally(submissions, g.admin_user.id)
            db.commit()
        except SQLAlchemyError:
            db.rollback()
            current_app.logger.exception("Nie udało się zarchiwizować zgłoszeń dla formularza %s.", form_id)
            flash("Nie udało się zarchiwizować zgłoszeń. Spróbuj ponownie.", "error")
            return redirect(_safe_next_target() or url_for("admin.submissions_list", form_id=form_id))
    flash(f"Zarchiwizowano zgłoszenia: {archived_count}.", "success")
    if missing_count:
        flash(f"Pominięto {missing_count} nieistniejących zgłoszeń.", "warning")
    return redirect(_safe_next_target() or url_for("admin.submissions_list", form_id=form_id))


def archive_submissions_transactionally(submissions: list[FormSubmission], actor_id: int) -> int:
    now = datetime.now(timezone.utc)
    count = 0
    for submission in submissions:
        if submission.deleted_at is None:
            submission.deleted_at = now
            submission.deleted_by_user_id = actor_id
            count += 1
    return count


def _permanent_delete_success_message(count: int) -> str:
    if count == 1:
        return "Trwale usunięto zgłoszenie."
    noun = "zgłoszenia" if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14) else "zgłoszeń"
    return f"Trwale usunięto {count} {noun}."


@bp.post("/forms/<int:form_id>/submissions/permanent-delete")
@bp.post("/forms/<int:form_id>/submissions/<int:submission_pk>/permanent-delete", endpoint="submission_permanent_delete")
@login_required
@role_required(ROLE_SUPER_ADMIN)
def submissions_permanent_delete(form_id: int, submission_pk: int | None = None):
    archive_target = submission_pk is not None or request.form.get("return_to") == "archive"
    target = url_for("admin.submissions_archive" if archive_target else "admin.submissions_list", **({} if archive_target else {"form_id": form_id}))
    raw_ids = [str(submission_pk)] if submission_pk is not None else request.form.getlist("submission_pk_ids")
    if not raw_ids or any(not item.isascii() or not item.isdecimal() or int(item) <= 0 for item in raw_ids):
        flash("Wybierz poprawne identyfikatory zgłoszeń.", "error")
        return redirect(target)
    submission_ids = list(dict.fromkeys(int(item) for item in raw_ids))
    service = current_app.extensions["services"].submission_permanent_delete_service
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        try:
            paths = service.delete(db, form=form, submission_ids=submission_ids, actor=g.admin_user)
            db.commit()
        except SubmissionPermanentDeleteError as exc:
            db.rollback()
            flash(str(exc), "error")
            return redirect(target)
        except Exception:
            db.rollback()
            current_app.logger.exception("Nie udało się trwale usunąć zgłoszeń dla formularza %s.", form_id)
            flash("Nie udało się trwale usunąć zgłoszeń. Dane pozostały bez zmian.", "error")
            return redirect(target)
    failed_paths = service.delete_files(paths, db_factory=db_session_factory())
    if failed_paths:
        current_app.logger.error("Nie usunięto %s plików po trwałym usunięciu zgłoszeń dla formularza %s.", len(failed_paths), form_id)
        flash("Zgłoszenia usunięto, ale część plików wymaga ręcznego usunięcia z magazynu.", "warning")
    flash(_permanent_delete_success_message(len(submission_ids)), "success")
    return redirect(target)


@bp.post("/submissions/permanent-delete")
@login_required
@role_required(ROLE_SUPER_ADMIN)
def submissions_permanent_delete_archive():
    target = url_for("admin.submissions_archive")
    raw_ids = request.form.getlist("submission_pk_ids")
    if not raw_ids or any(not item.isascii() or not item.isdecimal() or int(item) <= 0 for item in raw_ids):
        flash("Wybierz poprawne identyfikatory zgłoszeń.", "error")
        return redirect(target)
    wanted = set(int(item) for item in raw_ids)
    service = current_app.extensions["services"].submission_permanent_delete_service
    with db_session_factory()() as db:
        submissions = list(db.execute(select(FormSubmission).where(FormSubmission.id.in_(wanted))
            .execution_options(include_deleted_submissions=True).with_for_update()).scalars())
        if len(submissions) != len(wanted) or any(item.deleted_at is None for item in submissions):
            flash("Nie znaleziono wszystkich wybranych zgłoszeń w archiwum.", "error")
            return redirect(target)
        forms = {item.slug: item for item in db.execute(select(Form).where(
            Form.slug.in_({submission.form_slug for submission in submissions})
        )).scalars()}
        if any(submission.form_slug not in forms for submission in submissions):
            flash("Nie znaleziono formularza dla wybranego zgłoszenia.", "error")
            return redirect(target)
        paths = []
        try:
            for slug in sorted({submission.form_slug for submission in submissions}):
                form = ensure_form_access(db, forms[slug].id, manage=True)
                paths.extend(service.delete(db, form=form, submission_ids=[
                    submission.id for submission in submissions if submission.form_slug == slug
                ], actor=g.admin_user))
            db.commit()
        except Exception:
            db.rollback()
            current_app.logger.exception("Nie udało się trwale usunąć zgłoszeń z archiwum.")
            flash("Nie udało się trwale usunąć zgłoszeń. Dane pozostały bez zmian.", "error")
            return redirect(target)
    failed_paths = service.delete_files(paths, db_factory=db_session_factory())
    if failed_paths:
        current_app.logger.error("Nie usunięto %s plików po trwałym usunięciu zgłoszeń z archiwum.", len(failed_paths))
        flash("Zgłoszenia usunięto, ale część plików wymaga ręcznego usunięcia z magazynu.", "warning")
    flash(_permanent_delete_success_message(len(wanted)), "success")
    return redirect(target)


def _decision_error_frames(exc: Exception) -> str:
    """Keep failure location in logs without SQL parameters or mail content."""
    return " > ".join(
        f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
        for frame in extract_tb(exc.__traceback__)[-8:]
    )


def save_officer_decision(db, form, submission, decision_value: str, reason_value: str, *, skip_unchanged: bool = False,
                          conditional_deadline: str = "", conditional_requested: bool = False) -> dict:
    if submission.form_version_id and submission.form_version is None:
        raise WorkflowTransitionError("Brak wersji workflow przypisanej do zgłoszenia.")
    historical_definition = (submission.form_version.definition_json if submission.form_version else form.definition_json) or {}
    workflow_config = historical_definition.get("workflow") or {}
    current_step = current_workflow_step(submission, historical_definition)
    current_step_config = next((item for item in workflow_config.get("steps") or [] if str(item.get("id") or "") == current_step), {})
    workflow_allows_decision = bool(current_step_config and (current_step_config.get("requires_officer_action") or current_step_config.get("type") == "manual_decision" or current_step_config.get("decisions")))
    if workflow_config.get("flow_mode") == "explicit":
        workflow_allows_decision = current_step_config.get("stage_type") == "decision" and current_step_config.get("decision_scope") == "submission"
    if (workflow_config.get("steps") and not workflow_allows_decision) or (not workflow_config.get("steps") and not can_edit_application_decision(submission)):
        return {
            "invalid_stage": True,
            "missing_reason": False,
            "skipped": False,
            "schema_warning": False,
            "send_mail": False,
        }
    decision = str(decision_value or "").strip()
    decision_service = current_app.extensions["services"].decision_definition_service
    decision_definition = decision_service.resolve(submission, decision, scope="submission")
    category = str(decision_definition.get("semantic_category") or "neutral")

    if category == "positive":
        validation = current_app.extensions["services"].verification_checklist_service.validate_for_decision(
            db, submission, decision="accepted", workflow_step=current_step,
            include_sensitive_labels=current_app.extensions["services"].verification_checklist_service.can_view_sensitive_data(
                db, g.admin_user, form
            ),
        )
        if not validation.valid:
            return {
                "invalid_stage": False, "missing_reason": False, "skipped": False,
                "schema_warning": False, "send_mail": False, "checklist_errors": list(validation.errors),
            }

    if category == "positive" and not conditional_requested:
        from services.form_version_service import FormVersionService

        errors = FormVersionService().submission_data_errors(
            submission,
            historical_definition,
            step=current_step,
            db=db,
        )
        if errors:
            return {
                "invalid_stage": False,
                "missing_reason": False,
                "skipped": False,
                "schema_warning": False,
                "send_mail": False,
                "checklist_errors": [
                    "Przed pozytywną decyzją uzupełnij wymagane dane formularza."
                ],
            }

    reason = str(reason_value or "").strip() if category != "positive" or "require_reason" in decision_definition or "reason_required" in decision_definition else ""
    if decision_definition.get("reason_required", decision_definition.get("require_reason", category in {"negative", "correction"})) and not reason:
        return {"invalid_stage": False, "missing_reason": True, "skipped": False, "schema_warning": False, "send_mail": False}

    previous_decision = submission.officer_decision or ""
    previous_reason = submission.officer_decision_reason or ""
    previous_status = submission.process_status
    accepted_after_correction = category == "positive" and bool(submission.correction_completed_at)
    public_submission_id = submission.submission_id
    if skip_unchanged and decision == previous_decision and reason == previous_reason:
        return {"invalid_stage": False, "missing_reason": False, "skipped": True, "schema_warning": False, "send_mail": False}

    submission.officer_decision = decision
    submission.officer_decision_reason = reason

    workflow_service = current_app.extensions["services"].workflow_service
    previous_step = current_step

    target_step = (
        str(decision_definition.get("target_step") or "")
        or workflow_service.resolve_next_step(
            historical_definition,
            previous_step,
            decision,
        )
    )

    if category == "correction" and not target_step:
        target_step = "waiting_for_correction"
    elif category == "negative" and not target_step:
        target_step = "end_rejected"

    log_context = {
        "submission_id": public_submission_id,
        "submission_pk": submission.id,
        "form_id": form.id,
        "previous_step": previous_step,
        "target_step": target_step or "",
        "decision_code": decision,
        "decision_category": category,
    }

    configured_target = next(
        (
            item
            for item in workflow_config.get("steps") or []
            if str(item.get("id") or "") == str(target_step)
        ),
        None,
    )

    if workflow_config.get("flow_mode") == "explicit":
        if not configured_target or configured_target.get("active") is False:
            current_app.logger.warning(
                "officer_decision_invalid_target",
                extra={"event": "officer_decision_invalid_target", "operation": "officer_decision_validation",
                       "exception_type": "WorkflowTransitionError", **log_context},
            )
            raise WorkflowTransitionError("Decyzja wskazuje nieistniejący lub nieaktywny etap workflow.")

    if category == "positive":
        if not target_step:
            if workflow_config.get("steps"):
                raise WorkflowTransitionError("Decyzja nie ma skonfigurowanego etapu docelowego.")
            target_status = (
                ProcessStatus.ACCEPTED_WAITING_FOR_ADDITIONAL_FIELDS.value
                if has_additional_fields_after_acceptance(historical_definition)
                else ProcessStatus.OFFICER_ACCEPTED.value
            )
        else:
            target_status = workflow_service.status_for_step(historical_definition, target_step)

    elif category == "negative":
        target_status = (
            workflow_service.status_for_step(historical_definition, target_step)
            if workflow_config.get("steps") and target_step
            else ProcessStatus.OFFICER_REJECTED.value
        )

    elif category == "correction":
        target_status = (
            workflow_service.status_for_step(historical_definition, target_step)
            if workflow_config.get("steps") and target_step
            else WAITING_FOR_CORRECTION
        )

        submission.correction_required = "Tak"
        submission.correction_message = reason
        submission.correction_requested_at = datetime.now(timezone.utc)

    else:
        target_status = (
            workflow_service.status_for_step(historical_definition, target_step)
            if workflow_config.get("flow_mode") == "explicit" else submission.process_status
        )

    if workflow_config.get("flow_mode") == "explicit":
        try:
            workflow_service.validate_automatic_path(
                historical_definition, target_step, submission_data=submission.data_json or {},
            )
        except WorkflowTransitionError as exc:
            current_app.logger.warning(
                "officer_decision_preflight_failed",
                exc_info=True,
                extra={"event": "officer_decision_preflight_failed", "operation": "officer_decision_preflight",
                       "exception_type": type(exc).__name__, **log_context},
            )
            raise

    if category != "correction":
        submission.correction_required = "Nie"

    decision_at = datetime.now(timezone.utc)
    submission.updated_at = decision_at
    condition = None
    if conditional_requested:
        from services.submission_decision_service import ConditionalApproval
        from services.form_version_service import FormVersionError
        if category != "positive":
            raise WorkflowTransitionError("Warunkowo można zatwierdzić wyłącznie decyzję pozytywną.")
        try:
            condition = ConditionalApproval.begin(db, submission, deadline=conditional_deadline,
                reason=reason_value, actor_id=g.admin_user.id, target_step=target_step)
        except FormVersionError as exc:
            raise WorkflowTransitionError(str(exc)) from exc
        submission.officer_decision_reason = reason_value.strip()
    try:
        workflow_service.transition_submission(
            submission,
            target_status,
            actor="officer",
            reason="officer_decision",
            target_step=target_step,
            decision_code=decision,
            audit_operation_key=(
                f"officer-decision:{submission.id}:{decision_at.isoformat()}:{decision}"
            ),
            audit_permission="can_make_decision",
            audit_continuation={
                "kind": "officer_decision",
                "source_step": previous_step,
                "explicit_workflow": workflow_config.get("flow_mode") == "explicit",
                "accepted_after_correction": accepted_after_correction,
                "actor_id": g.admin_user.id,
            },
        )
        if condition:
            staged = pending_audit_state(submission)
            for entry in staged.get("events") or [staged["event"]]:
                entry["metadata"] = {**entry.get("metadata", {}), "conditional_approval": condition}
            submission.data_json = {**dict(submission.data_json or {}), "_audit_pending": staged}
        db.add(
            SubmissionDecision(
                submission_id=submission.id,
                public_submission_id=submission.submission_id,
                form_slug=submission.form_slug,
                decision=decision,
                decision_label=str(decision_definition.get("label") or decision),
                semantic_category=category,
                workflow_step=previous_step,
                target_step=target_step or "",
                justification=submission.officer_decision_reason,
                officer_id=getattr(g.admin_user, "id", None),
                officer_email=getattr(g.admin_user, "email", ""),
                previous_status=previous_status or "",
                target_status=target_status or "",
                email_requested=False,
                email_sent=False,
                decided_at=decision_at,
            )
        )
        db.commit()
    except (WorkflowTransitionError, SQLAlchemyError) as exc:
        db.rollback()
        context = {"event": "officer_decision_domain_failed", "operation": "officer_decision_domain",
                   "exception_type": type(exc).__name__, **log_context}
        if isinstance(exc, SQLAlchemyError):
            current_app.logger.error("officer_decision_domain_failed frames=%s", _decision_error_frames(exc), extra=context)
        else:
            current_app.logger.exception("officer_decision_domain_failed", extra=context)
        raise

    audit_marker = pending_audit_state(submission)
    if not _complete_required_audit(db, submission, audit_marker):
        return {
            "decision": decision,
            "invalid_stage": False,
            "missing_reason": False,
            "public_submission_id": public_submission_id,
            "schema_warning": False,
            "send_mail": False,
            "automatic_warning": False,
            "mail_warning": False,
            "audit_pending": True,
            "skipped": False,
        }

    current_app.logger.info(
        "officer_decision_saved",
        extra={
            "event": "officer_decision_saved",
            "operation": "officer_decision",
            "submission_pk": submission.id,
            "workflow_step": target_step or previous_step,
            "decision_category": category,
        },
    )

    workflow_service.dispatch_persisted_workflow_event(
        public_submission_id, source="workflow_transition_submission"
    )

    automatic_warning = False
    if workflow_config.get("flow_mode") == "explicit":
        try:
            row = workflow_service.submission_repository.get_by_id(public_submission_id)
            if row:
                workflow_service.run_automatic_steps(
                    row, historical_definition,
                    replaces_audit_operation_id=str(audit_marker.get("operation_id") or ""),
                )
                db.refresh(submission)
        except (WorkflowTransitionError, ValueError, SQLAlchemyError) as exc:
            if isinstance(exc, SQLAlchemyError):
                db.rollback()
            automatic_warning = True
            context = {"event": "officer_decision_automatic_workflow_failed",
                       "operation": "officer_decision_automatic_workflow",
                       "exception_type": type(exc).__name__, **log_context}
            if isinstance(exc, SQLAlchemyError):
                current_app.logger.error("officer_decision_automatic_workflow_failed frames=%s", _decision_error_frames(exc), extra=context)
            else:
                current_app.logger.error("officer_decision_automatic_workflow_failed", extra=context)

    mail_result = None
    mail_warning = False
    if not automatic_warning and (workflow_config.get("flow_mode") == "explicit" or accepted_after_correction):
        try:
            if workflow_config.get("flow_mode") == "explicit":
                mail_result = current_app.extensions["services"].mail_dispatch_service.dispatch_workflow_decision_event(
                    db=db, form=form, submission=submission, decision=None,
                    actor_id=g.admin_user.id, step_config=current_step_config,
                )
                db.commit()
            else:
                mail_result = current_app.extensions["services"].mail_dispatch_service.dispatch_correction_accepted(
                    public_submission_id
                )
            mail_warning = bool(mail_result and mail_result.status == "failed")
            if mail_warning:
                current_app.logger.warning(
                    "officer_decision_mail_failed_result",
                    extra={"event": "officer_decision_mail_failed_result", "operation": "officer_decision_mail",
                           "exception_type": "MailDispatchResult", **log_context},
                )
        except Exception as exc:
            db.rollback()
            mail_warning = True
            current_app.logger.error(
                "officer_decision_mail_failed frames=%s", _decision_error_frames(exc),
                extra={"event": "officer_decision_mail_failed", "operation": "officer_decision_mail",
                       "exception_type": type(exc).__name__, **log_context},
            )

    if not automatic_warning and not mail_warning:
        _finish_required_audit_continuation(db, submission, audit_marker)

    return {
        "decision": decision,
        "invalid_stage": False,
        "missing_reason": False,
        "public_submission_id": public_submission_id,
        "schema_warning": False,
        "send_mail": bool(mail_result and mail_result.sent),
        "automatic_warning": automatic_warning,
        "mail_warning": mail_warning,
        "audit_pending": False,
        "skipped": False,
    }


def _submission_form_config(db, form: Form, submission: FormSubmission) -> dict:
    version = current_app.extensions["services"].form_version_service.resolve_for_submission(db, submission)
    return dict(version.definition_json or {}) if version else dict(form.definition_json or {})
