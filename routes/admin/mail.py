from __future__ import annotations

import json
from pathlib import Path
import re
from types import SimpleNamespace

from flask import abort, current_app, flash, g, jsonify, redirect, render_template, request, url_for
from sqlalchemy import or_, select

from models import Form, FormSubmission, MailFooter, MailTemplate, MailTemplateAsset, User
from services.audit_log_service import AuditPendingError
from services.instruction_html_service import sanitize_instruction_html
from services.mail_template_service import (
    MailImportError,
    generate_text_from_html,
    import_mail_template_zip,
    parse_mail_content,
    render_platform_mail_html,
    sanitize_content_html,
    render_platform_mail_text,
    render_template_text,
)
from services.mail_template_editor_service import (
    build_variable_catalog,
)
from services import form_mail_catalog
from services.mail_dispatch_service import MailDispatchResult
from services.system_mail_registry import FORM_MAIL_TEMPLATE_LABELS
from services.workflow_mail_trigger_service import WorkflowMailTriggerService
from services.access_token_service import participant_link_token

from . import (
    MAIL_TEMPLATE_TYPES,
    ROLE_SUPER_ADMIN,
    bp,
    can_manage_form,
    db_session_factory,
    ensure_form_access,
    has_permission,
    list_accessible_forms,
    login_required,
    list_active_logos,
    parse_optional_int,
    permission_required,
    preview_mail_context,
    read_uploaded_template_file,
)


MAIL_TEMPLATE_LABELS = FORM_MAIL_TEMPLATE_LABELS
MAIL_PLACEHOLDER_PATTERN = re.compile(r"{{\s*([a-zA-Z_][a-zA-Z0-9_]*)")


def _include_submission_details_from_form() -> bool:
    values = request.form.getlist("include_submission_details")
    return "on" in values if values else True


@bp.route("/forms/<int:form_id>/submissions/<int:submission_pk>/mail", methods=["GET", "POST"])
@login_required
def submission_mail(form_id: int, submission_pk: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_send_email")
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        if submission.form_slug != form.slug:
            abort(404)
        can_view_sensitive_data = current_app.extensions["services"].permission_service.has_permission(
            db, g.admin_user, "can_view_sensitive_data", form=form
        )
        templates = db.execute(
            select(MailTemplate).where(MailTemplate.form_id == form.id, MailTemplate.is_active.is_(True)).order_by(MailTemplate.name)
        ).scalars().all()
        footers = db.execute(
            select(MailFooter)
            .where(or_(MailFooter.form_id == form.id, MailFooter.form_id.is_(None)), MailFooter.is_active.is_(True))
            .order_by(MailFooter.form_id.desc(), MailFooter.name)
        ).scalars().all()
        if request.method == "POST":
            if not can_view_sensitive_data:
                abort(403)
            try:
                current_app.extensions["services"].audit_log_service.require_no_pending(submission)
            except AuditPendingError as exc:
                flash(str(exc), "error")
                return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
            try:
                result = send_admin_mail(db, form, submission, templates, footers)
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("admin.submission_mail", form_id=form.id, submission_pk=submission.id))
            db.commit()
            flash(*mail_flash(result))
            return redirect(url_for("admin.submission_detail", form_id=form.id, submission_pk=submission.id))
        resolved_footer = current_app.extensions["services"].mail_dispatch_service.mail_footer_resolver.resolve(
            db,
            mail_type="manual",
            form=form,
            submission=submission,
        )
        return render_template(
            "admin/submissions/mail.html",
            form=form,
            submission=submission,
            templates=templates,
            template_payload=mail_template_payload(templates),
            footers=footers,
            footer_usage_label=(
                "Używana jest stopka formularza"
                if resolved_footer and resolved_footer.form_id == form.id
                else "Używana jest stopka ogólna"
                if resolved_footer
                else "Brak aktywnej stopki e-mail"
            ),
            variable_catalog=_mail_variable_catalog(db, form, submission),
            can_view_sensitive_data=can_view_sensitive_data,
            attachment_candidates=(current_app.extensions["services"].submission_document_service.mail_attachment_candidates(
                submission, include_sensitive=True) if can_view_sensitive_data else []),
        )


@bp.post("/forms/<int:form_id>/submissions/mail-selected")
@login_required
def submissions_mail_selected(form_id: int):
    selected_ids = request.form.getlist("submission_ids") or request.form.getlist("selected_submission_ids")
    selected_ids = [str(item).strip() for item in selected_ids if str(item).strip()]
    if not selected_ids:
        flash("Zaznacz co najmniej jedno zgloszenie.", "error")
        return redirect(url_for("admin.submissions_list", form_id=form_id))

    selected_numeric_ids = {int(item) for item in selected_ids if item.isdigit()}
    selected_public_ids = set(selected_ids)
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_send_email")
        can_view_sensitive_data = current_app.extensions["services"].permission_service.has_permission(
            db, g.admin_user, "can_view_sensitive_data", form=form)
        submissions = db.execute(select(FormSubmission).where(FormSubmission.form_slug == form.slug)).scalars().all()
        submissions = [
            submission
            for submission in submissions
            if submission.submission_id in selected_public_ids or submission.id in selected_numeric_ids
        ]
        templates = db.execute(
            select(MailTemplate).where(MailTemplate.form_id == form.id, MailTemplate.is_active.is_(True)).order_by(MailTemplate.name)
        ).scalars().all()
        footers = db.execute(
            select(MailFooter)
            .where(or_(MailFooter.form_id == form.id, MailFooter.form_id.is_(None)), MailFooter.is_active.is_(True))
            .order_by(MailFooter.form_id.desc(), MailFooter.name)
        ).scalars().all()
        if request.form.get("compose") == "1" and request.form.get("send_now") != "1":
            preview_submission = submissions[0] if submissions else None
            return render_template(
                "admin/submissions/mail_bulk.html",
                form=form,
                submissions=submissions,
                templates=templates,
                template_payload=mail_template_payload(templates),
                variable_catalog=_mail_variable_catalog(db, form, preview_submission),
                missing_email_submissions=[item for item in submissions if not str(item.email or "").strip()],
                attachment_groups=[{"submission": item, "files": (current_app.extensions["services"].submission_document_service.mail_attachment_candidates(
                    item, include_sensitive=True) if can_view_sensitive_data else [])} for item in submissions],
                can_view_sensitive_data=can_view_sensitive_data,
            )
        if not can_view_sensitive_data:
            abort(403)
        manual_template = _manual_template_from_request()
        summary = {"sent": 0, "failed": 0, "skipped": 0}
        skipped_ids = []
        for submission in submissions:
            try:
                current_app.extensions["services"].audit_log_service.require_no_pending(submission)
            except AuditPendingError:
                summary["skipped"] += 1
                skipped_ids.append(submission.submission_id)
                continue
            try:
                result = send_selected_submission_mail(
                    db, form, submission, templates, footers,
                    trigger_event=request.form.get("trigger_event", "manual_bulk").strip() or "manual_bulk",
                    manual_template=manual_template,
                    attachment_ids=request.form.getlist(f"attachment_ids_{submission.id}"),
                )
            except ValueError:
                summary["failed"] += 1
                continue
            summary[result.status] = summary.get(result.status, 0) + 1
            if result.status == "skipped":
                skipped_ids.append(submission.submission_id)
        db.commit()
    flash(
        f"Wiadomości: wysłane {summary.get('sent', 0)}, pominięte {summary.get('skipped', 0)}, błędy {summary.get('failed', 0)}."
        + (f" Pominięte zgłoszenia: {', '.join(skipped_ids)}." if skipped_ids else ""),
        "success" if summary.get("sent", 0) else "error",
    )
    return redirect(url_for("admin.submissions_list", form_id=form_id))


@bp.route("/forms/<int:form_id>/mail-templates")
@login_required
def mail_templates_list(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        items = form_mail_catalog.catalog(db, form)
        shown, applied = form_mail_catalog.filter_items(items, request.args)
        return render_template(
            "admin/mail_templates/list.html",
            form=form,
            items=shown,
            stats=form_mail_catalog.stats(items),
            applied=applied,
            filters=form_mail_catalog.FILTERS,
            sorts=form_mail_catalog.SORTS,
            is_filtered=bool(applied["q"] or applied["state"] or applied["sending"]),
            read_only=not can_manage_form(db, g.admin_user, form.id),
        )


@bp.get("/mail-templates")
@login_required
def mail_templates_index():
    with db_session_factory()() as db:
        forms = list_accessible_forms(db, g.admin_user)
        return render_template("admin/mail_templates/index.html", forms=forms)


@bp.route("/forms/<int:form_id>/mail-templates/new", methods=["GET", "POST"])
@bp.route("/forms/<int:form_id>/mail-templates/<int:template_id>/edit", methods=["GET", "POST"])
@login_required
def mail_template_edit(form_id: int, template_id: int | None = None):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        template = db.get(MailTemplate, template_id) if template_id else MailTemplate(
            form_id=form.id, name="", subject="", html_body="", show_process_status=True
        )
        if not template or template.form_id != form.id:
            abort(404)
        if request.method == "POST":
            trigger_service = WorkflowMailTriggerService()
            stages = trigger_service.stage_options(form)
            previous_binding = trigger_service.binding_for_template(template, stages)
            automatic = request.form.get("automatic") == "on"
            is_active = request.form.get("is_active") == "on"
            subject = request.form.get(
                "subject", template.subject or ""
            ).strip()

            if automatic and is_active and not subject:
                flash(
                    "Uzupełnij temat wiadomości, aby włączyć automatyczną wysyłkę.",
                    "error",
                )
                return redirect(request.url), 303
            stage_id = str(request.form.get("trigger_stage") or "").strip()
            decision_id = str(request.form.get("trigger_decision") or "").strip()
            stage = next((item for item in stages if item["value"] == stage_id), None)
            if automatic and (stage is None or decision_id and not any(
                item["value"] == decision_id for item in stage["decisions"]
            )):
                flash("Wybierz etap i decyzję z aktualnego workflow.", "error")
                return redirect(request.url), 303
            uploaded_html = read_uploaded_template_file("html_file", {".html"})
            uploaded_txt = read_uploaded_template_file("txt_file", {".txt"})
            template.name = request.form.get("name", "").strip() or "Szablon"
            template.template_type = request.form.get("template_type", "").strip() or "custom"
            template.mail_type = request.form.get("mail_type", "html_text").strip() or "html_text"
            template.subject = subject
            template.content_title = request.form.get("content_title", "").strip()
            raw_html = uploaded_html if uploaded_html is not None else request.form.get("body_html", request.form.get("html_body", "")).strip()
            raw_text = uploaded_txt if uploaded_txt is not None else request.form.get("body_text", request.form.get("text_body", "")).strip()
            parsed = parse_mail_content(raw_html, raw_text) if raw_html else None
            content_html = parsed.body_html if parsed else raw_html
            content_text = raw_text or generate_text_from_html(content_html)
            template.content_html = content_html
            template.content_text = content_text
            template.html_body = content_html
            template.text_body = content_text
            template.instruction_html = request.form.get("instruction_html", "").strip()
            template.instruction_text = request.form.get("instruction_text", "").strip()
            template.footer_note = request.form.get("footer_note", "").strip()
            template.use_platform_layout = request.form.get("use_platform_layout", "on") == "on"
            template.show_process_status = request.form.get("show_process_status") == "on"
            template.include_submission_details = _include_submission_details_from_form()
            if parsed and not template.content_title:
                template.content_title = parsed.title
            if parsed and not template.instruction_text and not template.instruction_html:
                template.instruction_html = parsed.instruction_html
                template.instruction_text = parsed.instruction_text
                template.footer_note = template.footer_note or parsed.footer_note
            if automatic or previous_binding["automatic"] or template.trigger_event == WorkflowMailTriggerService.MARKER or not template.id:
                template.trigger_event = WorkflowMailTriggerService.MARKER
                template.trigger_status = stage_id if automatic else ""
                template.trigger_decision = decision_id if automatic else ""
                template.is_default_for_status = automatic
            template.is_active = request.form.get("is_active") == "on"
            db.add(template)
            db.commit()
            _log_template_change("saved", form.id, template.id)
            flash(f"Zapisano szablon „{template.name}”.", "success")
            return redirect(url_for("admin.mail_templates_list", form_id=form.id))
        return _render_form_editor(db, form, template)


@bp.post("/forms/<int:form_id>/mail-templates/preview")
@login_required
def mail_template_preview(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        sample_submission = None
        raw_submission_id = request.form.get("preview_submission_id", "").strip()
        submission_id = parse_optional_int(raw_submission_id)
        if raw_submission_id and not submission_id:
            abort(400)
        if submission_id:
            candidate = db.get(FormSubmission, submission_id)
            if not candidate or candidate.form_slug != form.slug:
                abort(404)
            if not has_permission(db, "can_view_submissions", form=form, submission=candidate):
                abort(403)
            sample_submission = candidate
        context = _safe_preview_context(db, form, sample_submission)
        trigger_catalog = WorkflowMailTriggerService().options_for_form(form)
        selected_event = request.form.get("trigger_event", "").strip()
        selected_status = request.form.get("trigger_status", "").strip()
        selected_decision = request.form.get("trigger_decision", "").strip()
        context.update(
            {
                "trigger_event": selected_event,
                "trigger_status": selected_status,
                "trigger_decision": selected_decision,
            }
        )
        if selected_status:
            status_option = next(
                (item for item in trigger_catalog["statuses"] if item["value"] == selected_status),
                None,
            )
            context["process_status"] = selected_status
            context["process_status_label"] = (
                status_option["label"] if status_option else selected_status
            )
            context["status_label"] = context["process_status_label"]
        if selected_decision:
            context["officer_decision"] = selected_decision
        body_html = sanitize_content_html(request.form.get("body_html", ""))
        instruction_html = sanitize_content_html(request.form.get("instruction_html", ""))
        template = SimpleNamespace(
            name=request.form.get("name", "").strip() or "Wiadomość",
            content_title=request.form.get("content_title", "").strip(),
            content_html=body_html,
            html_body=body_html,
            content_text=request.form.get("body_text", ""),
            text_body=request.form.get("body_text", ""),
            instruction_html=instruction_html,
            instruction_text=request.form.get("instruction_text", ""),
            footer_note=request.form.get("footer_note", ""),
            include_submission_details=_include_submission_details_from_form(),
        )
        try:
            source_values = [
                request.form.get("subject", ""),
                request.form.get("content_title", ""),
                request.form.get("body_html", ""),
                request.form.get("body_text", ""),
                request.form.get("instruction_html", ""),
                request.form.get("instruction_text", ""),
                request.form.get("footer_note", ""),
            ]
            unknown_variables = sorted(
                {
                    name
                    for source in source_values
                    for name in MAIL_PLACEHOLDER_PATTERN.findall(source or "")
                    if name not in context
                }
            )
            return jsonify(
                {
                    "ok": True,
                    "subject": render_template_text(request.form.get("subject", ""), context),
                    "title": render_template_text(request.form.get("content_title", ""), context),
                    "html": render_platform_mail_html(template, context),
                    "text": render_platform_mail_text(template, context),
                    "unknown_variables": unknown_variables,
                    "warnings": [
                        f"Nierozpoznana zmienna: {{{{ {name} }}}}" for name in unknown_variables
                    ],
                }
            )
        except Exception:
            current_app.logger.exception("mail_template_preview_failed form_id=%s", form_id)
            return jsonify({"ok": False, "error": "Nie udało się wyrenderować podglądu. Sprawdź składnię zmiennych."}), 400


@bp.get("/forms/<int:form_id>/mail-variables")
@login_required
def form_mail_variables(form_id: int):
    with db_session_factory()() as db:
        form = db.get(Form, form_id) or abort(404)
        permission_service = current_app.extensions["services"].permission_service
        if not any(permission_service.has_permission(db, g.admin_user, key, form=form)
                   for key in ("can_send_email", "can_edit_form")):
            abort(403)
        submission = None
        raw_submission_id = request.args.get("submission_id", "").strip()
        submission_pk = parse_optional_int(raw_submission_id)
        if raw_submission_id and not submission_pk:
            abort(400)
        if submission_pk:
            candidate = db.get(FormSubmission, submission_pk)
            if not candidate or candidate.form_slug != form.slug:
                abort(404)
            if not has_permission(db, "can_view_submissions", form=form, submission=candidate):
                abort(403)
            submission = candidate
        return jsonify(_mail_variable_payload(form, submission, db=db))


@bp.get("/submissions/<int:submission_pk>/mail-variables")
@login_required
def submission_mail_variables(submission_pk: int):
    with db_session_factory()() as db:
        submission = db.get(FormSubmission, submission_pk) or abort(404)
        form = db.execute(select(Form).where(Form.slug == submission.form_slug)).scalar_one_or_none() or abort(404)
        ensure_form_access(db, form.id)
        return jsonify(_mail_variable_payload(form, submission, db=db))


@bp.post("/forms/<int:form_id>/mail-templates/<int:template_id>/delete")
@login_required
def mail_template_delete(form_id: int, template_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        template = db.get(MailTemplate, template_id) or abort(404)
        if template.form_id != form.id:
            abort(404)
        name = template.name
        db.delete(template)
        db.commit()
        _log_template_change("deleted", form_id, template_id)
        flash(f"Usunięto szablon „{name}”.", "success")
    return redirect(url_for("admin.mail_templates_list", form_id=form_id))


def _log_template_change(action: str, form_id: int, template_id: int, **details) -> None:
    current_app.logger.info(
        "form_mail_template_%s form_id=%s template_id=%s", action, form_id, template_id,
        extra={"event": f"form_mail_template_{action}", "operation": "form_mail_template", "form_id": form_id,
               "template_id": template_id, "actor_user_id": g.admin_user.id, **details},
    )


def _owned_template(db, form, template_id: int) -> MailTemplate:
    template = db.get(MailTemplate, template_id)
    if template is None or template.form_id != form.id:
        abort(404)
    return template


_COPIED_FIELDS = ("template_type", "mail_type", "subject", "content_title", "content_intro", "content_html", "content_text",
                  "html_body", "text_body", "instruction_html", "instruction_text", "footer_note", "use_platform_layout",
                  "show_process_status", "include_submission_details")


@bp.post("/forms/<int:form_id>/mail-templates/<int:template_id>/duplicate")
@login_required
def mail_template_duplicate(form_id: int, template_id: int):
    """Copy content and settings; the copy is switched off and not sent automatically until reviewed."""
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        source = _owned_template(db, form, template_id)
        copy = MailTemplate(form_id=form.id, name=f"{source.name} (kopia)"[:255], is_active=False,
                            trigger_event=WorkflowMailTriggerService.MARKER, trigger_status="", trigger_decision="",
                            is_default_for_status=False,
                            **{field: getattr(source, field) for field in _COPIED_FIELDS})
        db.add(copy)
        db.commit()
        _log_template_change("duplicated", form_id, copy.id, source_template_id=template_id)
        flash(f"Utworzono kopię „{copy.name}”. Jest wyłączona — sprawdź ją i włącz, gdy będzie gotowa.", "success")
        return redirect(url_for("admin.mail_template_edit", form_id=form_id, template_id=copy.id))


@bp.post("/forms/<int:form_id>/mail-templates/<int:template_id>/toggle")
@login_required
def mail_template_toggle(form_id: int, template_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        template = _owned_template(db, form, template_id)
        enable = request.form.get("enable") == "1"
        if enable and template.is_default_for_status and not (template.subject or "").strip():
            flash("Uzupełnij temat wiadomości, zanim włączysz wysyłkę automatyczną.", "error")
            return redirect(url_for("admin.mail_template_edit", form_id=form_id, template_id=template_id))
        template.is_active = enable
        db.commit()
        _log_template_change("enabled" if enable else "disabled", form_id, template_id)
        flash(f"Szablon „{template.name}” jest teraz {'włączony' if enable else 'wyłączony'}.", "success")
    return redirect(request.form.get("next") if _safe_list_return(request.form.get("next"), form_id)
                    else url_for("admin.mail_templates_list", form_id=form_id))


def _safe_list_return(target: str | None, form_id: int) -> bool:
    prefix = url_for("admin.mail_templates_list", form_id=form_id)
    return bool(target) and (target == prefix or target.startswith(prefix + "?"))


@bp.get("/forms/<int:form_id>/mail-templates/<int:template_id>/export")
@login_required
def mail_template_export(form_id: int, template_id: int):
    """Content and settings only: no SMTP data, recipients, submissions or attachments."""
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        template = _owned_template(db, form, template_id)
        kind = request.args.get("format", "json")
        stem = re.sub(r"[^A-Za-z0-9_-]+", "-", template.name or "szablon").strip("-")[:60] or "szablon"
        if kind == "html":
            body, mimetype, extension = template.content_html or template.html_body or "", "text/html", "html"
        elif kind == "txt":
            body, mimetype, extension = template.content_text or template.text_body or "", "text/plain", "txt"
        else:
            body = json.dumps({
                "format": "form-mail-template", "version": 1, "name": template.name,
                **{field: getattr(template, field) for field in _COPIED_FIELDS},
            }, ensure_ascii=False, indent=2)
            mimetype, extension = "application/json", "json"
        response = current_app.response_class(body, mimetype=f"{mimetype}; charset=utf-8")
        response.headers["Content-Disposition"] = f'attachment; filename="{stem}.{extension}"'
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response


@bp.route("/forms/<int:form_id>/mail-templates/import-html", methods=["GET", "POST"])
@login_required
def mail_template_import_html(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        if request.method == "GET":
            return render_template(
                "admin/mail_templates/import_html.html",
                form=form,
                template_types=MAIL_TEMPLATE_TYPES,
                **_mail_trigger_template_context(form),
            )

        uploaded_html = read_uploaded_template_file("html_file", {".html"})
        uploaded_txt = read_uploaded_template_file("txt_file", {".txt"})
        raw_html = uploaded_html if uploaded_html is not None else request.form.get("body_html", "").strip()
        raw_text = uploaded_txt if uploaded_txt is not None else request.form.get("body_text", "").strip()
        if not raw_html:
            flash("Wgraj plik HTML albo wklej HTML.", "error")
            return render_template(
                "admin/mail_templates/import_html.html",
                form=form,
                template_types=MAIL_TEMPLATE_TYPES,
                **_mail_trigger_template_context(form),
            ), 400

        parsed = parse_mail_content(raw_html, raw_text)
        content_text = raw_text or generate_text_from_html(parsed.body_html)
        template = MailTemplate(
            form_id=form.id,
            name=request.form.get("name", "").strip() or parsed.title or "Szablon maila",
            template_type=request.form.get("template_type", "").strip() or "custom",
            mail_type="html_text",
            subject=request.form.get("subject", "").strip(),
            content_title=request.form.get("content_title", "").strip() or parsed.title,
            content_html=parsed.body_html,
            content_text=content_text,
            html_body=parsed.body_html,
            text_body=content_text,
            instruction_html=parsed.instruction_html,
            instruction_text=parsed.instruction_text,
            footer_note=parsed.footer_note,
            use_platform_layout=True,
            trigger_event=request.form.get("trigger_event", "").strip(),
            trigger_status=request.form.get("trigger_status", "").strip(),
            trigger_decision=request.form.get("trigger_decision", "").strip(),
            is_default_for_status=request.form.get("is_default_for_status") == "on",
            # Import nigdy nie zmienia wysyłki: szablon powstaje wyłączony, a włącza go administrator po sprawdzeniu.
            is_active=False,
        )
        db.add(template)
        db.flush()
        db.commit()
        _log_template_change("imported", form.id, template.id, source="html")
        flash("Zaimportowano szablon jako wyłączony. Sprawdź podgląd i włącz go w ustawieniach, gdy będzie gotowy.", "success")
        return redirect(url_for("admin.mail_template_edit", form_id=form.id, template_id=template.id))


@bp.route("/forms/<int:form_id>/mail-templates/import-zip", methods=["GET", "POST"])
@login_required
def mail_template_import_zip(form_id: int):
    if g.admin_user.role != ROLE_SUPER_ADMIN:
        abort(403)
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        if request.method == "GET":
            return render_template(
                "admin/mail_templates/import_zip.html",
                form=form,
                template_types=MAIL_TEMPLATE_TYPES,
                **_mail_trigger_template_context(form),
            )

        uploaded_file = request.files.get("zip_file")
        if not uploaded_file or not uploaded_file.filename:
            flash("Wybierz paczke ZIP.", "error")
            return render_template(
                "admin/mail_templates/import_zip.html",
                form=form,
                template_types=MAIL_TEMPLATE_TYPES,
                **_mail_trigger_template_context(form),
            ), 400
        try:
            parsed = import_mail_template_zip(uploaded_file.read())
            template = MailTemplate(
                form_id=form.id,
                name=request.form.get("name", "").strip() or parsed.title or Path(uploaded_file.filename).stem or "Szablon ZIP",
                template_type=request.form.get("template_type", "").strip() or "custom",
                mail_type="html_text",
                subject=request.form.get("subject", "").strip(),
                content_title=request.form.get("content_title", "").strip() or parsed.title,
                content_html=parsed.body_html,
                content_text=parsed.body_text or generate_text_from_html(parsed.body_html),
                html_body=parsed.body_html,
                text_body=parsed.body_text or generate_text_from_html(parsed.body_html),
                instruction_html=parsed.instruction_html,
                instruction_text=parsed.instruction_text,
                footer_note=parsed.footer_note,
                use_platform_layout=True,
                trigger_event=request.form.get("trigger_event", "").strip(),
                trigger_status=request.form.get("trigger_status", "").strip(),
                trigger_decision=request.form.get("trigger_decision", "").strip(),
                is_default_for_status=request.form.get("is_default_for_status") == "on",
                # Import nigdy nie zmienia wysyłki: szablon powstaje wyłączony, a włącza go administrator po sprawdzeniu.
                is_active=False,
            )
            db.add(template)
            db.flush()
            for asset in parsed.assets:
                db.add(MailTemplateAsset(template_id=template.id, **asset))
            db.commit()
        except MailImportError as exc:
            flash(str(exc), "error")
            return render_template(
                "admin/mail_templates/import_zip.html",
                form=form,
                template_types=MAIL_TEMPLATE_TYPES,
                **_mail_trigger_template_context(form),
            ), 400

        _log_template_change("imported", form.id, template.id, source="zip")
        flash("Zaimportowano szablon jako wyłączony. Sprawdź podgląd i włącz go w ustawieniach, gdy będzie gotowy.", "success")
        return redirect(url_for("admin.mail_template_edit", form_id=form.id, template_id=template.id))


@bp.route("/forms/<int:form_id>/mail-footers")
@login_required
def mail_footers_list(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        footers = db.execute(select(MailFooter).where(MailFooter.form_id == form.id).order_by(MailFooter.name)).scalars().all()
        return render_template("admin/mail_footers/list.html", form=form, footers=footers)


@bp.route("/forms/<int:form_id>/mail-footers/new", methods=["GET", "POST"])
@bp.route("/forms/<int:form_id>/mail-footers/<int:footer_id>/edit", methods=["GET", "POST"])
@login_required
def mail_footer_edit(form_id: int, footer_id: int | None = None):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        footer = db.get(MailFooter, footer_id) if footer_id else db.execute(
            select(MailFooter).where(MailFooter.form_id == form.id).order_by(MailFooter.is_default.desc(), MailFooter.id)
        ).scalars().first()
        footer = footer or MailFooter(form_id=form.id, name="Stopka formularza", html_body="")
        if not footer or footer.form_id != form.id:
            abort(404)
        logos = list_active_logos(db)
        if request.method == "POST":
            try:
                _update_mail_footer_from_form(footer)
            except ValueError as exc:
                flash(str(exc), "error")
                return render_template(
                    "admin/mail_footers/edit.html",
                    form=form,
                    footer=footer,
                    logos=logos,
                    is_global=False,
                    global_footer=_global_mail_footer(db),
                    footer_usage_label="Używana jest stopka formularza",
                ), 400
            selected_logo_id = parse_optional_int(request.form.get("logo_id"))
            from . import can_select_active_logo

            if selected_logo_id and not can_select_active_logo(db, selected_logo_id):
                abort(403)
            footer.logo_id = selected_logo_id
            footer.logo_path = ""
            footer.is_default = True
            if footer.is_default:
                for item in db.execute(select(MailFooter).where(MailFooter.form_id == form.id)).scalars().all():
                    item.is_default = False
            db.add(footer)
            db.commit()
            flash("Stopka maila zostala zapisana.", "success")
            return redirect(url_for("admin.mail_footers_list", form_id=form.id))
        global_footer = _global_mail_footer(db)
        return render_template(
            "admin/mail_footers/edit.html",
            form=form,
            footer=footer,
            logos=logos,
            is_global=False,
            global_footer=global_footer,
            footer_usage_label=(
                "Używana jest stopka ogólna"
                if footer.use_global or (footer.id is not None and not footer.is_active)
                else "Używana jest stopka formularza"
            ),
        )


@bp.route("/mail-footer", methods=["GET", "POST"])
@login_required
@permission_required("can_manage_site")
def global_mail_footer_edit():
    with db_session_factory()() as db:
        footer = _global_mail_footer(db) or MailFooter(form_id=None, name="Stopka ogólna", html_body="", is_default=True)
        logos = list_active_logos(db)
        if request.method == "POST":
            try:
                _update_mail_footer_from_form(footer)
            except ValueError as exc:
                flash(str(exc), "error")
                return render_template(
                    "admin/mail_footers/edit.html",
                    form=None,
                    footer=footer,
                    logos=logos,
                    is_global=True,
                    global_footer=footer,
                    footer_usage_label="Używana jest stopka ogólna",
                ), 400
            footer.form_id = None
            footer.is_default = True
            footer.use_global = False
            selected_logo_id = parse_optional_int(request.form.get("logo_id"))
            from . import can_select_active_logo

            if selected_logo_id and not can_select_active_logo(db, selected_logo_id):
                abort(403)
            footer.logo_id = selected_logo_id
            footer.logo_path = ""
            for item in db.execute(select(MailFooter).where(MailFooter.form_id.is_(None))).scalars().all():
                item.is_default = False
            db.add(footer)
            db.commit()
            flash("Stopka ogólna została zapisana.", "success")
            return redirect(url_for("admin.global_mail_footer_edit"))
        return render_template(
            "admin/mail_footers/edit.html",
            form=None,
            footer=footer,
            logos=logos,
            is_global=True,
            global_footer=footer,
            footer_usage_label="Używana jest stopka ogólna",
        )


def _global_mail_footer(db) -> MailFooter | None:
    return db.execute(
        select(MailFooter).where(MailFooter.form_id.is_(None)).order_by(MailFooter.is_default.desc(), MailFooter.id)
    ).scalars().first()


def _update_mail_footer_from_form(footer: MailFooter) -> None:
    alignment = str(request.form.get("logo_alignment") or "left").strip()
    if alignment not in {"left", "center", "right"}:
        raise ValueError("Wybierz prawidłowe wyrównanie logo.")
    position = str(request.form.get("logo_position") or "top").strip()
    if position not in {"top", "bottom", "left", "right", "inline"}:
        raise ValueError("Wybierz prawidłowe położenie logo.")
    width = _parse_footer_logo_dimension(
        request.form.get("logo_width"),
        minimum=20,
        maximum=800,
        label="Szerokość logo",
    )
    height = _parse_footer_logo_dimension(
        request.form.get("logo_height"),
        minimum=20,
        maximum=400,
        label="Wysokość logo",
    )

    footer.name = request.form.get("name", "").strip() or ("Stopka ogólna" if footer.form_id is None else "Stopka formularza")
    footer.html_body = sanitize_instruction_html(request.form.get("html_body", ""))
    footer.contact_html = sanitize_instruction_html(request.form.get("contact_html", ""))
    footer.legal_text = sanitize_instruction_html(request.form.get("legal_text", ""))
    footer.logo_alignment = alignment
    footer.logo_position = position
    footer.logo_width = width
    footer.logo_height = height
    footer.links = _parse_footer_links(request.form.get("links_text", ""))
    footer.is_active = request.form.get("is_active") == "on"
    footer.use_global = request.form.get("use_global") == "on"


def _parse_footer_logo_dimension(value: str | None, *, minimum: int, maximum: int, label: str) -> int | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ValueError(f"{label} musi być liczbą całkowitą od {minimum} do {maximum} px.") from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{label} musi mieć wartość od {minimum} do {maximum} px.")
    return parsed


def _parse_footer_links(value: str) -> list[dict[str, str]]:
    links = []
    for raw_line in str(value or "").splitlines()[:20]:
        label, separator, url = raw_line.partition("|")
        url = url.strip()
        if not separator or not label.strip() or not url.lower().startswith(("https://", "http://", "mailto:", "tel:")):
            continue
        links.append({"label": label.strip()[:120], "url": url[:1000]})
    return links


def send_admin_mail(db, form, submission, templates: list[MailTemplate], footers: list[MailFooter]):
    template_id = int(request.form.get("template_id") or 0)
    footer_id = int(request.form.get("footer_id") or 0)
    template = _manual_template_from_request() or next((item for item in templates if item.id == template_id), None)
    if templates and template is None:
        template = templates[0]
    footer = next((item for item in footers if item.id == footer_id), None) if footer_id else select_default_footer(footers, form_id=form.id)
    from form_loader import EMAIL_REGEX

    to_email = request.form.get("to_email", "").strip() or str(submission.email or "").strip()
    # Dokładnie jeden adresat: bez list adresów w jednym polu.
    if (not to_email or len(to_email) > 254 or not EMAIL_REGEX.fullmatch(to_email)
            or any(char in to_email for char in ',;<>"()[]\\')):
        raise ValueError("Podaj jeden poprawny adres e-mail odbiorcy.")
    return send_mail_for_submission(
        db,
        form,
        submission,
        template=template,
        log_template=template,
        footer=footer,
        to_email=to_email,
        subject_template=getattr(template, "subject", ""),
        event_type="manual",
        attachment_ids=request.form.getlist("attachment_ids"),
    )


def send_selected_submission_mail(
    db,
    form,
    submission,
    templates: list[MailTemplate],
    footers: list[MailFooter],
    *,
    trigger_event: str,
    manual_template=None,
    attachment_ids=None,
):
    template = manual_template or select_mail_template(templates, submission, trigger_event) or (templates[0] if templates else None)
    footer = select_default_footer(footers, form_id=form.id)
    return send_mail_for_submission(
        db,
        form,
        submission,
        template=template,
        log_template=template,
        footer=footer,
        to_email=submission.email,
        subject_template=getattr(template, "subject", ""),
        event_type=trigger_event,
        attachment_ids=attachment_ids,
    )


def select_mail_template(templates: list[MailTemplate], submission: FormSubmission, trigger_event: str) -> MailTemplate | None:
    return current_app.extensions["services"].mail_dispatch_service.select_template(templates, submission, trigger_event)


def select_default_footer(footers: list[MailFooter], *, form_id: int) -> MailFooter | None:
    form_footer = next(
        (item for item in footers if item.form_id == form_id and item.is_default and item.is_active and not item.use_global),
        None,
    )
    if form_footer:
        current_app.logger.info("mail_footer_selected scope=form footer_id=%s form_id=%s", form_footer.id, form_id)
        return form_footer
    global_footer = next((item for item in footers if item.form_id is None and item.is_default and item.is_active), None)
    if global_footer:
        current_app.logger.info("mail_footer_selected scope=global footer_id=%s form_id=%s", global_footer.id, form_id)
        return global_footer
    current_app.logger.info("mail_footer_selected scope=none form_id=%s", form_id)
    return None


def _manual_template_from_request():
    subject = str(request.form.get("subject") or "").strip()
    html_body = str(request.form.get("html_body") or "").strip()
    text_body = str(request.form.get("text_body") or "").strip()
    if not any((subject, html_body, text_body)):
        return None
    return SimpleNamespace(
        id=None,
        subject=subject,
        content_title="Wiadomość",
        content_html=sanitize_content_html(html_body),
        content_text=text_body,
        html_body=sanitize_content_html(html_body),
        text_body=text_body,
        instruction_html="",
        instruction_text="",
        footer_note="",
        use_platform_layout=True,
        is_active=True,
    )


def mail_template_payload(templates: list[MailTemplate]) -> list[dict]:
    return [
        {
            "id": str(template.id),
            "subject": template.subject or "",
            "html_body": template_body_html(template),
            "text_body": template_body_text(template),
        }
        for template in templates
    ]


def template_body_html(template) -> str:
    return (
        getattr(template, "content_html", "")
        or getattr(template, "html_body", "")
        or getattr(template, "body_html", "")
        or getattr(template, "content_intro", "")
        or ""
    )


def template_body_text(template) -> str:
    return (
        getattr(template, "content_text", "")
        or getattr(template, "text_body", "")
        or getattr(template, "body_text", "")
        or ""
    )


def _safe_preview_context(db, form, submission=None) -> dict:
    context = preview_mail_context(form, submission)
    for key in ("access_token", "participant_action_url", "podpisz_url", "pobierz_url", "document_url", "correction_url", "signed_agreement_download_link"):
        if key in context:
            context[key] = "Dane ukryte — sekret techniczny"
        nested = context.get("submission")
        if isinstance(nested, dict) and key in nested:
            nested[key] = "Dane ukryte — sekret techniczny"
    if submission is None or current_app.extensions["services"].permission_service.has_permission(
        db, g.admin_user, "can_view_sensitive_data", form=form
    ):
        return context
    from models import FormVersion
    from services.admin_submission_service import BUILTIN_SENSITIVE_FIELDS
    definition = form.definition_json or {}
    if submission is not None and submission.form_version_id:
        version = db.get(FormVersion, submission.form_version_id)
        if version and version.form_id == form.id:
            definition = version.definition_json or definition
    classified = {
        str(field.get("name") or field.get("key") or "")
        for field in definition.get("fields", []) if isinstance(field, dict)
        and (str(field.get("data_classification") or field.get("sensitivity") or "normal") != "normal"
             or field.get("type") == "repeatable_group" and any(
                 str(child.get("data_classification") or child.get("sensitivity") or "normal") != "normal"
                 for child in field.get("fields") or [] if isinstance(child, dict)))
    }
    for key in BUILTIN_SENSITIVE_FIELDS | classified:
        if key in context:
            context[key] = "Dane ukryte — brak uprawnienia"
        for nested_key in ("submission", "data_json"):
            nested = context.get(nested_key)
            if isinstance(nested, dict) and key in nested:
                nested[key] = "Dane ukryte — brak uprawnienia"
    return context


def _mail_variable_payload(form, submission=None, *, db=None) -> dict:
    context = _safe_preview_context(db, form, submission) if db is not None else preview_mail_context(form, submission)
    groups = _mail_variable_catalog(db, form, submission, context) if db is not None else build_variable_catalog(form, context)
    can_view_sensitive = db is not None and current_app.extensions["services"].permission_service.has_permission(
        db, g.admin_user, "can_view_sensitive_data", form=form)
    return {
        "form_id": form.id,
        "submission_id": submission.id if submission else None,
        "attachments": (current_app.extensions["services"].submission_document_service.mail_attachment_candidates(
            submission, include_sensitive=True) if submission and can_view_sensitive else []),
        "categories": [
            {
                "name": group["category"],
                "variables": group["variables"],
            }
            for group in groups
        ],
    }


def _mail_variable_catalog(db, form, submission=None, context=None):
    from models import FormVersion

    definition = form.definition_json or {}
    if submission is not None and submission.form_version_id:
        version = db.get(FormVersion, submission.form_version_id)
        if version is not None and version.form_id == form.id:
            definition = version.definition_json or {}
    can_view_sensitive = current_app.extensions["services"].permission_service.has_permission(
        db, g.admin_user, "can_view_sensitive_data", form=form)
    return build_variable_catalog(
        form, context if context is not None else _safe_preview_context(db, form, submission),
        definition=definition, include_sensitive=can_view_sensitive, actual_values=submission is not None,
        include_form_fields=submission is None or not submission.form_version_id,
    )


def _mail_trigger_template_context(form) -> dict:
    catalog = WorkflowMailTriggerService().options_for_form(form)
    return {
        "trigger_catalog": catalog,
        "trigger_events": catalog["events"],
        "trigger_statuses": catalog["statuses"],
        "trigger_decisions": catalog["decisions"],
    }


def send_mail_for_submission(
    db,
    form,
    submission,
    *,
    template,
    footer,
    to_email: str,
    subject_template: str,
    event_type: str,
    log_template=None,
    attachment_ids=None,
):
    files = current_app.extensions["services"].submission_document_service.list_documents(submission.submission_id)
    service = current_app.extensions["services"].mail_dispatch_service
    try:
        attachments = current_app.extensions["services"].submission_document_service.load_mail_attachments(
            submission, attachment_ids or [], include_sensitive=True)
    except ValueError as exc:
        log = service.log_email(db, form=form, submission=submission, template=log_template or template,
            footer=footer, to_email=to_email, subject=subject_template, sent_by_id=g.admin_user.id,
            status="failed", event_type=event_type, error_message=str(exc))
        return MailDispatchResult("failed", to_email, subject_template, str(exc), log)
    return service.dispatch_to_submission(
        db=db,
        form=form,
        submission=submission,
        template=template,
        footer=footer,
        to_email=to_email,
        subject_template=subject_template,
        event_type=event_type,
        sent_by_id=g.admin_user.id,
        files=files,
        attachments=attachments,
        context_builders={
            "documents_to_sign_url_builder": lambda item: url_for(
                "documents.documents_to_sign",
                submission_id=item.submission_id,
                token=participant_link_token(item, purpose='mail'),
                _external=True,
            ),
            "document_url_builder": lambda item, filename: current_app.extensions["services"].document_service.build_download_url(
                {"form_slug": item.form_slug, "submission_id": item.submission_id, "access_token": participant_link_token(item, purpose='mail')},
                filename,
            ),
        },
        logo_url_builder=lambda logo: url_for("public_forms.logo_asset", logo_id=logo.id, filename=logo.filename, _external=True),
    )


def mail_flash(result):
    if result.status == "sent":
        recipient = f" do {result.recipient}" if result.recipient else ""
        return f"Mail wyslany{recipient}.", "success"
    reason = result.error_message or "Brak szczegolow bledu."
    if result.status == "skipped":
        return f"Mail nie zostal wyslany: {reason}", "error"
    return f"Nie udalo sie wyslac maila: {reason}", "error"


# ---------- wspólny edytor wiadomości: szablony formularza ----------
# Edytor formularza korzysta z tych samych komponentów co edytor wiadomości systemowych
# (static/js/mail_template_editor, templates/admin/mail_editor). Zapis pozostaje klasycznym
# POST-em formularza, więc kontrakt pól i dotychczasowe szablony się nie zmieniają.

FORM_PREVIEW_SCENARIOS = {"standard": "Dane przykładowe"}
_URL_HINTS = ("_url", "_link", "url", "link")
_PREVIEW_FIELDS = ("name", "content_title", "instruction_html", "instruction_text", "footer_note")


def _form_variables(db, form, context) -> list[dict]:
    """Variable catalog in the shape the shared editor uses: name, label, kind, example, category."""
    items = []
    for group in _mail_variable_catalog(db, form, None, context):
        for variable in group["variables"]:
            name = variable["name"]
            items.append({
                "name": name, "label": variable["label"], "category": group["category"],
                "kind": "url" if name.endswith(_URL_HINTS) else "text",
                "example": variable["example"] if len(variable["example"]) <= 120 and "<" not in variable["example"] else "",
                "syntax": "{{ " + name + " }}",
            })
    return items


def _form_content() -> dict[str, str]:
    """Editor fields; both the shared editor names and the historical ones are accepted."""
    return {
        "subject": str(request.form.get("subject") or ""),
        "html_body": str(request.form.get("html_body", request.form.get("body_html", "")) or ""),
        "text_body": str(request.form.get("text_body", request.form.get("body_text", "")) or ""),
    }


def _form_validation(form, content: dict[str, str], variables: list[dict], context: dict, *, sending: bool,
                     extra: str | None = None) -> dict:
    """The shared checks with what this form offers; ``extra`` are the remaining template texts (title, notes)."""
    from services.mail_template_validation import check_content, summary

    if extra is None:
        extra = " ".join(str(request.form.get(name) or "") for name in ("content_title", "instruction_html", "instruction_text", "footer_note"))
    allowed = {item["name"] for item in variables} | set(context)
    issues = check_content(
        subject=content["subject"], html_body=content["html_body"] + extra, text_body=content["text_body"], allowed=allowed,
        url_names={item["name"] for item in variables if item["kind"] == "url"} | {"mail_action_url"},
        contexts=(context,), text_required=False, subject_level="error" if sending else "warning",
    )
    return summary(issues)


def _form_template_object(content: dict[str, str], values=None):
    """Editor content shaped like a saved template; ``values`` (a template) replaces the posted settings."""
    def value(name: str) -> str:
        return str((getattr(values, name, "") if values is not None else request.form.get(name)) or "")

    body_html = sanitize_content_html(content["html_body"])
    text = content["text_body"] or generate_text_from_html(body_html)
    return SimpleNamespace(
        name=value("name").strip() or "Wiadomość", subject=content["subject"], content_title=value("content_title").strip(),
        content_html=body_html, html_body=body_html, content_text=text, text_body=text,
        instruction_html=sanitize_content_html(value("instruction_html")), instruction_text=value("instruction_text"),
        footer_note=value("footer_note"),
        include_submission_details=(values.include_submission_details is not False if values is not None
                                    else _include_submission_details_from_form()),
    )


def _form_preview_context(db, form, scenario: str) -> dict:
    """Synthetic data by default. A real submission only on explicit choice, masked by permissions."""
    submission = None
    if scenario.startswith("submission:"):
        submission_id = parse_optional_int(scenario.split(":", 1)[1])
        candidate = db.get(FormSubmission, submission_id) if submission_id else None
        if not candidate or candidate.form_slug != form.slug:
            abort(404)
        if not has_permission(db, "can_view_submissions", form=form, submission=candidate):
            abort(403)
        submission = candidate
    context = _safe_preview_context(db, form, submission)
    if request.form.get("show_process_status") == "off":
        context.update(process_status="", process_status_label="", current_stage="", current_stage_label="", status_label="")
    return context


def _render_form_preview(db, form, template, context: dict) -> dict:
    from .mail_settings import _mail_logo_url

    services = current_app.extensions["services"]
    return services.mail_layout_preview_service.render_form(
        db, form=form, template=template, context=context,
        layout=services.mail_settings_service.get_layout(db), logo_url_builder=_mail_logo_url)


def _sending() -> bool:
    """The edited template would be sent automatically once saved: then a missing subject is an error."""
    return request.form.get("is_active") == "on" and request.form.get("automatic") == "on"


@bp.post("/forms/<int:form_id>/mail-templates/editor-preview")
@login_required
def mail_template_editor_preview(form_id: int):
    """Unsaved form template through the platform layout and footer, isolated for the preview frame."""
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        content = _form_content()
        context = _form_preview_context(db, form, str(request.form.get("scenario") or "standard"))
        validation = _form_validation(form, content, _form_variables(db, form, context), context, sending=_sending())
        if any(item["code"] in {"syntax", "call", "tag", "filter", "test"} for item in validation["issues"]):
            return jsonify({"ok": False, "error": "Podgląd jest niedostępny, dopóki szablon zawiera błędy składni.",
                            "validation": validation}), 422
        try:
            preview = _render_form_preview(db, form, _form_template_object(content), context)
        except Exception:  # noqa: BLE001 - template errors of many kinds; the editor shows the last good preview
            current_app.logger.warning("mail_template_preview_failed form_id=%s", form_id, exc_info=True)
            return jsonify({"ok": False, "error": "Nie udało się przygotować podglądu.", "validation": validation}), 422
        finally:
            db.rollback()
    return jsonify({"ok": True, **preview, "validation": validation})


@bp.post("/forms/<int:form_id>/mail-templates/editor-import")
@login_required
def mail_template_editor_import(form_id: int):
    """Analyse an uploaded file for the editor. Nothing is saved or activated."""
    from .system_mail_templates import MAX_IMPORT_BYTES, analyse_mail_file

    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            return jsonify({"ok": False, "error": "Wybierz plik."}), 422
        raw = upload.read(MAX_IMPORT_BYTES + 1)
        if len(raw) > MAX_IMPORT_BYTES:
            return jsonify({"ok": False, "error": "Plik jest większy niż 2 MB."}), 422
        try:
            content, warnings = analyse_mail_file(upload.filename, raw)
        except MailImportError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 422
        context = _safe_preview_context(db, form, None)
        validation = _form_validation(form, content, _form_variables(db, form, context), context, sending=False)
    return jsonify({"ok": True, "content": content, "warnings": warnings, "validation": validation})


@bp.post("/forms/<int:form_id>/mail-templates/editor-test-send")
@login_required
def mail_template_editor_test_send(form_id: int):
    """One [TEST] message with synthetic data to a panel account. No workflow, no submission history."""
    from .system_mail_templates import allowed_test_recipients, consume_test_quota, deliver_test_message

    recipient = str(request.form.get("recipient") or "").strip().lower()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        content = _form_content()
        context = _form_preview_context(db, form, "standard")
        validation = _form_validation(form, content, _form_variables(db, form, context), context, sending=False)
        if not validation["ok"]:
            return jsonify({"ok": False, "error": "Popraw błędy w wiadomości przed wysyłką testową.", "validation": validation}), 422
        if recipient not in allowed_test_recipients(db):
            return jsonify({"ok": False, "error": "Wiadomość testową można wysłać tylko na adres konta w panelu."}), 422
        if not consume_test_quota(db, f"form_mail_test:{form.id}"):
            return jsonify({"ok": False, "error": "Wysłano zbyt wiele wiadomości testowych. Odczekaj chwilę."}), 429
        try:
            preview = _render_form_preview(db, form, _form_template_object(content), context)
        except Exception:  # noqa: BLE001
            return jsonify({"ok": False, "error": "Nie można przygotować wiadomości dla danych przykładowych."}), 422
        config = current_app.extensions["services"].mail_settings_service.resolve_smtp(db, form, current_app.config)
        error = deliver_test_message(db, config=config, recipient=recipient, preview=preview, form=form, label=f"form:{form.id}")
        if error:
            return jsonify({"ok": False, "error": error}), 502
    return jsonify({"ok": True, "message": f"Wysłano wiadomość testową na adres {recipient}."})


def editor_fields(template) -> dict[str, str]:
    """Saved content for the editor; empty values stay empty, literal texts such as "None" stay as written."""
    return {
        "subject": template.subject or "",
        "html_body": template.content_html or template.html_body or "",
        "text_body": template.content_text or template.text_body or "",
    }


def _render_form_editor(db, form, template):
    """The shared message editor for one form template. Opening it never writes to the database."""
    from .system_mail_templates import smtp_status

    services = current_app.extensions["services"]
    # Podgląd domyślnie na danych przykładowych; prawdziwe zgłoszenie tylko po świadomym wyborze.
    recent = db.execute(
        select(FormSubmission.id, FormSubmission.submission_id).where(FormSubmission.form_slug == form.slug)
        .order_by(FormSubmission.created_at.desc()).limit(10)
    ).all()
    scenarios = dict(FORM_PREVIEW_SCENARIOS)
    scenarios.update({f"submission:{row.id}": f"Zgłoszenie {row.submission_id or row.id}" for row in recent})
    fields = editor_fields(template)
    context = _safe_preview_context(db, form, None)
    variables = _form_variables(db, form, context)
    trigger_service = WorkflowMailTriggerService()
    trigger_catalog = trigger_service.options_for_form(form)
    trigger_stages = trigger_service.stage_options(form)
    trigger_binding = trigger_service.binding_for_template(template, trigger_stages)
    validation = _form_validation(
        form, fields, variables, context, sending=bool(template.is_active and trigger_binding["automatic"]),
        extra=" ".join(str(getattr(template, name) or "") for name in ("content_title", "instruction_html", "instruction_text", "footer_note")))
    try:
        preview = _render_form_preview(db, form, _form_template_object(fields, template), context)
    except Exception:  # noqa: BLE001 - a broken saved template still opens, with the error in the checks
        current_app.logger.warning("mail_template_editor_preview_failed form_id=%s", form.id, exc_info=True)
        preview = {"html": "", "text": "", "subject": "", "source_html": ""}
    finally:
        db.rollback()
    groups: dict[str, list] = {}
    for item in variables:
        groups.setdefault(item["category"], []).append(item)
    smtp_ready, smtp_summary = smtp_status(db, form)
    recipients = [email for (email,) in db.execute(select(User.email).where(User.is_active.is_(True)).order_by(User.email))]
    logos = [{"id": logo.id, "name": logo.name, "insert_url": url_for(
        "public_forms.logo_asset", logo_id=logo.id, filename=logo.filename, _external=True)} for logo in list_active_logos(db)]
    urls = {"preview": url_for("admin.mail_template_editor_preview", form_id=form.id),
            "import": url_for("admin.mail_template_editor_import", form_id=form.id),
            "test_send": url_for("admin.mail_template_editor_test_send", form_id=form.id)}
    if template.id:
        urls["export"] = url_for("admin.mail_template_export", form_id=form.id, template_id=template.id, format="json")
    editor_state = {
        "kind": "form", "type": f"form-{form.id}-{template.id or 'new'}", "name": template.name or "",
        "content": fields, "draft": None, "active_number": None, "variables": variables, "required_links": [],
        "scenarios": scenarios, "logos": logos, "validation": validation,
        "layout_color": services.mail_settings_service.get_layout(db)["primary_color"], "urls": urls,
    }
    return render_template(
        "admin/mail_templates/edit.html",
        form=form, template=template, fields=fields, validation=validation, variable_groups=list(groups.items()),
        scenarios=scenarios, test_scenarios=FORM_PREVIEW_SCENARIOS, preview_html=preview["html"], preview_subject=preview["subject"], preview_text=preview["text"],
        template_types=MAIL_TEMPLATE_TYPES, template_labels=MAIL_TEMPLATE_LABELS,
        trigger_catalog=trigger_catalog, trigger_stages=trigger_stages, trigger_binding=trigger_binding,
        smtp_ready=smtp_ready, smtp_summary=smtp_summary, recipients=recipients, admin_email=g.admin_user.email,
        editor_state=editor_state, list_url=url_for("admin.mail_templates_list", form_id=form.id),
    )
