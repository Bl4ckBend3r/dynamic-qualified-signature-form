from __future__ import annotations

from urllib.parse import quote as url_quote
import json
import re
from copy import deepcopy
from datetime import datetime
from io import BytesIO
from pathlib import PurePosixPath

from flask import abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for
from jinja2 import TemplateSyntaxError, UndefinedError, meta
from jinja2.sandbox import SecurityError
from sqlalchemy import func, or_, select
from werkzeug.exceptions import HTTPException

from services.form_access_service import generate_share_token

from form_loader import FIELD_STAGE_AFTER_ACCEPTANCE, FIELD_STAGE_INITIAL
from models import (
    DecisionTypeDefinition,
    Form,
    FormField,
    FormRegulation,
    FormSubmission,
    FormVersion,
    Logo,
    SubmissionTraining,
    User,
    VerificationChecklistDefinition,
    VerificationChecklistItemDefinition,
)
from services.verification_checklist_service import VerificationChecklistError
from services.admin_form_service import (
    build_form_definition_from_admin_form,
    form_editor_conflict,
    form_editor_revision,
    get_declaration_training_field,
    normalize_admin_form_definition,
    normalize_field_stage,
    sync_form_fields,
    validate_admin_form_config,
)
from services.form_config_service import TRIGGER_DESCRIPTIONS
from services.instruction_html_service import sanitize_form_description_html
from services.form_builder_service import (
    FormBuilderError,
    LAYOUT_WIDTHS,
    apply_builder_state,
    builder_revision,
    field_references_for_messages,
    serialize_builder_fields,
)
from services.field_availability_service import FieldAvailabilityService
from services.form_version_service import (
    FORM_VERSION_DRAFT,
    FORM_VERSION_PUBLISHED,
    FormVersionError,
    FormVersionValidationError,
)
from services.training_availability_service import TrainingAvailabilityService
from services.documents.agreement_builder_service import (
    AGREEMENT_DOCUMENT_CONTEXT_ADMIN_DRAFT,
    default_agreement_builder_document,
    normalize_agreement_builder_document,
    render_agreement_builder_template,
    resolve_agreement_document_config,
    validate_agreement_builder_document,
)
from services.documents.agreement_template_context_service import AgreementVariableCatalog, agreement_preview_context, agreement_variable_catalog
from services.documents.declaration_template_context_service import (
    DeclarationVariableCatalog,
    declaration_builder_variable_catalog,
    declaration_preview_context,
    declaration_variable_catalog,
)
from services.documents.document_builder_service import (
    builder_activation_state,
    builder_known_variables,
    default_document_builder_document,
    normalize_document_builder_document,
    render_document_builder_template,
    validate_document_builder_document,
)
from services.documents.docx_template_parser import DocxTemplateParseError
from services.process_instruction_service import (
    instruction_status_options,
    normalize_instruction_config,
    reconcile_instruction_config,
)
from services.site_document_service import (
    save_document_upload,
    update_form_regulation_from_upload,
)
from services.submission_training_service import lock_form_seats
from services.training_catalog_service import TrainingCatalogService
from services.training_service import parse_training_snapshots
from services.upload_validation import UploadValidationError
from services.workflow_config_service import (
    WorkflowConfigNormalizer,
    repair_agreement_confirmation_path,
    workflow_status_options,
)
from services.decision_definition_service import DecisionDefinitionError
from pdf_generator import create_document_environment, render_document_html
from services.form_access_service import (
    encrypt_share_token,
    decrypt_share_token,
    verify_share_token,
)

from . import (
    ROLE_SUPER_ADMIN,
    active_fields_for_form,
    bp,
    can_manage_form,
    can_select_logo,
    db_session_factory,
    ensure_form_access,
    field_options_text,
    has_permission,
    list_accessible_forms,
    list_selectable_logos,
    login_required,
    normalize_slug,
    parse_field_options,
    parse_int,
    parse_optional_int,
    permission_required,
)
FORM_ACCESS_MODES = {
    "public",
    "unlisted",
    "disabled",
}


def apply_form_access_mode(form: Form, raw_mode: str | None) -> str:
    mode = str(raw_mode or "public").strip().lower()

    if mode not in FORM_ACCESS_MODES:
        mode = "public"

    if mode == "public":
        form.is_active = True
        form.is_public = True
        form.is_listed = True

    elif mode == "unlisted":
        form.is_active = True
        form.is_public = True
        form.is_listed = False

    elif mode == "disabled":
        form.is_active = False
        form.is_public = False
        form.is_listed = False

    return mode

FIELD_TYPES = [
    "text",
    "textarea",
    "email",
    "tel",
    "number",
    "date",
    "time",
    "select",
    "radio",
    "checkbox",
    "pesel",
    "file",
    "repeatable_group",
    "static_text",
]
FORM_EDITOR_TABS = {
    "basic",
    "fields",
    "trainings",
    "declaration",
    "agreement",
    "workflow",
    "instructions",
    "emails",
    "documents",
    "appearance",
    "permissions",
    "advanced",
}
FIELD_STAGES = [
    (FIELD_STAGE_INITIAL, "Podstawowe"),
    (FIELD_STAGE_AFTER_ACCEPTANCE, "Dodatkowe pole po akceptacji"),
]
LOGO_ALIGNMENTS = {"left", "center", "right"}


def _field_workflow_context(form: Form) -> tuple[dict, list[dict]]:
    service = FieldAvailabilityService()
    definition = normalize_admin_form_definition(form.definition_json or {})
    if not service.workflow_steps(form.definition_json or {}):
        # Formularz publiczny nie dostaje domyślnego przepływu panelu, więc pola formularza bez
        # własnego workflow muszą zachować historyczne etapy (initial_submission, after_officer_acceptance).
        definition = {key: value for key, value in definition.items() if key != "workflow"}
        return definition, [{"id": step_id, "admin_label": label} for step_id, label in FIELD_STAGES]
    return definition, service.workflow_steps(definition)


def _availability_from_form(form_data, prefix: str, definition: dict, workflow_steps: list[dict], *, fallback_field=None) -> list[dict]:
    marker = f"{prefix}availability_present"
    if marker not in form_data:
        if fallback_field is not None and getattr(fallback_field, "availability_json", None):
            return list(fallback_field.availability_json or [])
        legacy_stage = str(form_data.get(f"{prefix}stage") or FIELD_STAGE_INITIAL)
        return FieldAvailabilityService().normalize_field(
            {"stage": legacy_stage, "required": form_data.get(f"{prefix}required") == "on"}, definition
        )["availability"]
    availability = []
    for index, step in enumerate(workflow_steps):
        step_id = str(step.get("id") or "")
        visible = form_data.get(f"{prefix}availability_{index}_visible") == "on"
        editable = form_data.get(f"{prefix}availability_{index}_editable") == "on"
        required = form_data.get(f"{prefix}availability_{index}_required") == "on"
        if required and (not visible or not editable):
            raise ValueError(f'Pole nie może być wymagane w etapie "{step_id}", jeśli nie jest widoczne i edytowalne.')
        availability.append({"step": step_id, "visible": visible, "editable": visible and editable, "required": required})
    return availability


def _set_field_availability(field: FormField, availability: list[dict], definition: dict) -> None:
    field.availability_json = availability
    initial = FieldAvailabilityService().initial_step(definition)
    initial_permission = next((item for item in availability if item.get("step") == initial), {})
    field.required = bool(initial_permission.get("required"))
    first_visible = next((str(item.get("step")) for item in availability if item.get("visible")), initial)
    field.stage = first_visible


def _requested_editor_version_id() -> int | None:
    raw_value = request.form.get("form_version_id") or request.args.get("form_version_id")
    if raw_value in (None, ""):
        return None
    try:
        return int(raw_value)
    except (TypeError, ValueError):
        abort(409, description="Nieprawidłowy identyfikator wersji formularza.")

def _form_editor_url(
    form_id: int,
    *,
    tab: str | None = None,
    version_id: int | None = None,
) -> str:
    resolved_version_id = (
        version_id
        if version_id is not None
        else _requested_editor_version_id()
    )

    values = {"form_id": form_id}

    if tab:
        values["tab"] = tab

    if resolved_version_id is not None:
        values["form_version_id"] = resolved_version_id

    return url_for("admin.form_edit", **values)

EDITOR_CONFLICT_MESSAGE = (
    "Formularz został w międzyczasie zmieniony przez inną osobę lub w innej karcie. "
    "Twoje zmiany nie zostały zapisane. Poniżej są aktualne dane; wprowadź zmiany ponownie."
)


def lock_form_for_save(db, form: Form) -> None:
    """Take the SEC-045 lock and reload the form, so a save starts from the last committed definition."""
    if lock_form_seats(db, form.slug) is None:
        abort(409, description="Formularz został w międzyczasie zmieniony. Otwórz edytor ponownie.")


def _editable_form_version(db, form: Form, *, materialize: bool = False) -> FormVersion | None:
    if request.method == "POST":
        lock_form_for_save(db, form)
    service = current_app.extensions["services"].form_version_service
    if not service.has_versions(db, form.id):
        return None
    requested_version_id = _requested_editor_version_id()
    draft = service.editable_draft(db, form.id, version_id=requested_version_id)
    if not draft:
        abort(409, description="Opublikowane i archiwalne wersje są tylko do odczytu. Najpierw utwórz wersję roboczą.")
    if materialize:
        service.materialize_editor_mirror(db, form, draft)
    return draft


def _sync_editable_form_version(db, form: Form) -> FormVersion | None:
    return current_app.extensions["services"].form_version_service.sync_draft_from_legacy(
        db,
        form,
        actor_id=g.admin_user.id,
        version_id=_requested_editor_version_id(),
    )


class AgreementPreviewError(ValueError):
    """A controlled, administrator-facing agreement preview failure."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        missing_variables: list[str] | tuple[str, ...] = (),
        errors: list[dict] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.missing_variables = sorted({str(name) for name in missing_variables if str(name).strip()})
        self.errors = list(errors or [])

    def as_payload(self) -> dict:
        payload = {
            "ok": False,
            "error": str(self),
            "reason": self.reason,
            "missing_variables": self.missing_variables,
        }
        if self.errors:
            payload["errors"] = self.errors
        return payload


@bp.get("/forms")
@login_required
def forms_list():
    user = g.admin_user
    with db_session_factory()() as db:
        forms = list_accessible_forms(db, user)
        available_forms = list(forms)
        counts = {
            slug: count
            for slug, count in db.execute(
                select(FormSubmission.form_slug, func.count(FormSubmission.id)).group_by(FormSubmission.form_slug)
            ).all()
        }
        name_filter = str(request.args.get("name") or "").strip().casefold()
        slug_filter = str(request.args.get("slug") or "").strip().casefold()
        status_filter = str(request.args.get("status") or "").strip()
        status_filter = status_filter if status_filter in {"active", "inactive"} else ""
        public_filter = str(request.args.get("public") or "").strip()
        public_filter = public_filter if public_filter in {"yes", "no"} else ""
        label_filter = str(request.args.get("label") or "").strip().casefold()
        date_from = _form_filter_date(request.args.get("date_from"))
        date_to = _form_filter_date(request.args.get("date_to"))
        forms = [
            form for form in forms
            if (not name_filter or name_filter in str(form.name or "").casefold())
            and (not slug_filter or slug_filter in str(form.slug or "").casefold())
            and (not status_filter or (form.is_active if status_filter == "active" else not form.is_active))
            and (not public_filter or (form.is_public if public_filter == "yes" else not form.is_public))
            and (not label_filter or label_filter in str(form.label_text or "").casefold())
            and (not date_from or (form.created_at and form.created_at.date() >= date_from))
            and (not date_to or (form.created_at and form.created_at.date() <= date_to))
        ]
        sort_field = request.args.get("sort") if request.args.get("sort") in {
            "name", "slug", "sort_order", "status", "public", "submission_count", "created_at"
        } else "sort_order"
        direction = request.args.get("direction") if request.args.get("direction") in {"asc", "desc"} else "asc"
        forms.sort(key=lambda form: _form_sort_value(form, sort_field, counts), reverse=direction == "desc")
        total = len(forms)
        try:
            page = max(1, int(request.args.get("page") or 1))
        except ValueError:
            page = 1
        per_page = 50
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, pages)
        forms = forms[(page - 1) * per_page : page * per_page]
        pagination = {"page": page, "pages": pages, "total": total, "has_previous": page > 1, "has_next": page < pages}
        pagination_urls = _form_pagination_urls(pagination)
        sort_urls = _form_sort_urls(sort_field, direction)
        sla_view_form_ids = set(
            current_app.extensions["services"].permission_service.form_ids_with_permission(
                db, user, "can_view_submissions"
            )
        )
        training_form_ids = {
            form.id
            for form in available_forms
            if TrainingCatalogService.get_training_field(form) is not None
        }
        return render_template(
            "admin/forms/list.html",
            forms=forms,
            available_forms=available_forms,
            submission_counts=counts,
            filters=request.args,
            pagination=pagination,
            pagination_urls=pagination_urls,
            sort_urls=sort_urls,
            sla_view_form_ids=sla_view_form_ids,
            training_form_ids=training_form_ids,
        )


@bp.route("/decision-types", methods=["GET", "POST"])
@login_required
def decision_types():
    if g.admin_user.role != ROLE_SUPER_ADMIN:
        abort(403)
    service = current_app.extensions["services"].decision_definition_service
    with db_session_factory()() as db:
        if request.method == "POST":
            record_id = parse_optional_int(request.form.get("decision_type_id"))
            record = db.get(DecisionTypeDefinition, record_id) if record_id else None
            if record_id and not record:
                abort(404)
            try:
                service.save_definition(
                    db,
                    definition=record,
                    code=request.form.get("code", ""),
                    label=request.form.get("label", ""),
                    description=request.form.get("description", ""),
                    category=request.form.get("semantic_category", ""),
                    sort_order=parse_int(request.form.get("sort_order"), 0),
                    active=request.form.get("is_active") == "on",
                    actor_id=g.admin_user.id,
                )
                db.commit()
                flash("Zapisano typ decyzji.", "success")
            except DecisionDefinitionError as exc:
                db.rollback()
                flash(str(exc), "error")
            return redirect(url_for("admin.decision_types"))
        catalog = service.list_catalog(db)
        forms = db.execute(select(Form).order_by(Form.name, Form.id)).scalars().all()
        form_rows = []
        version_service = current_app.extensions["services"].form_version_service
        for form in forms:
            draft = version_service.editable_draft(db, form.id)
            workflow = (draft.definition_json or {}).get("workflow") if draft else {}
            form_rows.append({"form": form, "draft": draft, "steps": [item for item in (workflow or {}).get("steps", []) if isinstance(item, dict)], "assignments": (workflow or {}).get("decision_types", [])})
        return render_template("admin/forms/decision_types.html", catalog=catalog, form_rows=form_rows)


@bp.post("/decision-types/<int:decision_type_id>/assign")
@login_required
def decision_type_assign(decision_type_id: int):
    if g.admin_user.role != ROLE_SUPER_ADMIN:
        abort(403)
    with db_session_factory()() as db:
        definition = db.get(DecisionTypeDefinition, decision_type_id) or abort(404)
        form = db.get(Form, parse_int(request.form.get("form_id"))) or abort(404)
        draft = current_app.extensions["services"].form_version_service.editable_draft(db, form.id)
        if not draft:
            flash("Formularz nie ma wersji roboczej. Najpierw utwórz draft.", "error")
            return redirect(url_for("admin.decision_types"))
        try:
            current_app.extensions["services"].decision_definition_service.assign_to_draft(
                draft, definition, step_id=request.form.get("step_id", ""), target_step=request.form.get("target_step", ""),
                require_reason=request.form.get("require_reason") == "on",
                sort_order=parse_int(request.form.get("sort_order"), definition.sort_order),
                scope=request.form.get("scope", "both"), remove=request.form.get("action") == "remove",
            )
            from copy import deepcopy

            version_service = current_app.extensions["services"].form_version_service

            safe_definition = version_service._preserve_live_training_catalog(
                form,
                deepcopy(draft.definition_json or {}),
                draft.source_version.definition_json if draft.source_version else None,
            )

            version_service.update_definition(draft, safe_definition)
            version_service.apply_to_legacy_editor(
                db, form, safe_definition, preserve_operational_catalog=True)
            db.commit()
            flash("Przypisano decyzję do wersji roboczej formularza.", "success")
        except DecisionDefinitionError as exc:
            db.rollback()
            flash(str(exc), "error")
    return redirect(url_for("admin.decision_types"))


@bp.get("/forms/<int:form_id>/versions")
@login_required
def form_versions(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        service = current_app.extensions["services"].form_version_service
        versions = service.list_versions(db, form.id)
        diffs = {
            version.id: service.simple_diff(
                version.source_version.definition_json if version.source_version else {},
                version.definition_json,
            )
            for version in versions
        }
        published = next((item for item in versions if item.status == "published"), None)
        pending_migration_count = (db.scalar(select(func.count(FormSubmission.id)).where(
            FormSubmission.form_slug == form.slug,
            or_(FormSubmission.form_version_id.is_(None),
                FormSubmission.form_version_id != published.id),
        )) or 0) if published else 0
        return render_template(
            "admin/forms/versions.html",
            form=form,
            versions=versions,
            diffs=diffs,
            pending_migration_count=pending_migration_count,
            can_manage=can_manage_form(db, g.admin_user, form.id),
        )


@bp.route("/forms/<int:form_id>/checklists", methods=["GET", "POST"])
@login_required
def form_checklists(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=request.method == "POST")
        version_service = current_app.extensions["services"].form_version_service
        checklist_service = current_app.extensions["services"].verification_checklist_service
        draft = version_service.editable_draft(db, form.id)
        if request.method == "POST":
            if not draft:
                flash("Najpierw utwórz wersję roboczą formularza.", "error")
                return redirect(url_for("admin.form_versions", form_id=form.id))
            action = str(request.form.get("action") or "").strip()
            try:
                if action == "create_checklist":
                    checklist_service.create_checklist(
                        db, draft, name=request.form.get("name", ""),
                        workflow_step=request.form.get("workflow_step", ""),
                        position=parse_int(request.form.get("position")),
                    )
                elif action in {"update_checklist", "delete_checklist", "add_item"}:
                    checklist = db.get(VerificationChecklistDefinition, parse_int(request.form.get("checklist_id"))) or abort(404)
                    if checklist.form_version_id != draft.id:
                        abort(404)
                    if action == "delete_checklist":
                        checklist_service.delete_checklist(db, checklist)
                    elif action == "update_checklist":
                        checklist.name = str(request.form.get("name") or "").strip() or checklist.name
                        step = str(request.form.get("workflow_step") or "").strip()
                        checklist_service._require_workflow_step(draft, step)
                        checklist.workflow_step = step
                        checklist.position = parse_int(request.form.get("position"))
                        checklist.active = request.form.get("active") == "on"
                    else:
                        checklist_service.add_item(
                            db, checklist, key=request.form.get("key"), label=request.form.get("label"),
                            description=request.form.get("description"), position=parse_int(request.form.get("position")),
                            blocking=request.form.get("blocking") == "on", required=request.form.get("required") == "on",
                            document_required=request.form.get("document_required") == "on",
                            allow_not_applicable=request.form.get("allow_not_applicable") == "on",
                            sensitive=request.form.get("sensitive") == "on",
                        )
                elif action in {"update_item", "delete_item"}:
                    item = db.get(VerificationChecklistItemDefinition, parse_int(request.form.get("item_id"))) or abort(404)
                    if item.checklist.form_version_id != draft.id:
                        abort(404)
                    if action == "delete_item":
                        checklist_service.delete_item(db, item)
                    else:
                        item.label = str(request.form.get("label") or "").strip() or item.label
                        item.description = str(request.form.get("description") or "").strip()
                        item.position = parse_int(request.form.get("position"))
                        item.blocking = request.form.get("blocking") == "on"
                        item.required = request.form.get("required") == "on"
                        item.document_required = request.form.get("document_required") == "on"
                        item.allow_not_applicable = request.form.get("allow_not_applicable") == "on"
                        item.sensitive = request.form.get("sensitive") == "on"
                else:
                    abort(400)
                db.commit()
                flash("Zapisano konfigurację checklisty.", "success")
            except VerificationChecklistError as exc:
                db.rollback()
                flash(str(exc), "error")
            return redirect(url_for("admin.form_checklists", form_id=form.id))

        version = draft or version_service.resolve_published(db, form.id)
        checklists = checklist_service.list_for_version(db, version.id) if version else []
        steps = (((version.definition_json or {}).get("workflow") or {}).get("steps") or []) if version else []
        return render_template(
            "admin/forms/checklists.html", form=form, version=version, draft=draft,
            checklists=checklists, workflow_steps=steps,
            can_manage=can_manage_form(db, g.admin_user, form.id),
        )


@bp.get("/forms/<int:form_id>/versions/<int:version_id>/preview")
@login_required
def form_version_preview(form_id: int, version_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id)
        version = db.get(FormVersion, version_id) or abort(404)
        if version.form_id != form.id:
            abort(404)
        definition = normalize_admin_form_definition(deepcopy(version.definition_json or {}))
        return render_template(
            "admin/forms/version_preview.html",
            form=form,
            version=version,
            definition=definition,
        )


@bp.post("/forms/<int:form_id>/versions/<int:version_id>/clone")
@login_required
def form_version_clone(form_id: int, version_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        version = db.get(FormVersion, version_id) or abort(404)
        service = current_app.extensions["services"].form_version_service
        try:
            draft = service.clone_to_draft(
                db,
                form,
                version,
                actor_id=g.admin_user.id,
                bump=str(request.form.get("bump") or "minor"),
            )
            draft_label = draft.version_label
            draft_id = draft.id
            db.commit()
        except FormVersionError as exc:
            db.rollback()
            flash(str(exc), "error")
            return redirect(url_for("admin.form_versions", form_id=form.id))
    flash(f"Utworzono wersję roboczą {draft_label}.", "success")
    return redirect(url_for("admin.form_edit", form_id=form_id, form_version_id=draft_id))


@bp.post("/forms/<int:form_id>/versions/<int:version_id>/publish")
@login_required
def form_version_publish(form_id: int, version_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        version = db.get(FormVersion, version_id) or abort(404)
        service = current_app.extensions["services"].form_version_service
        try:
            if version.form_id != form.id:
                raise FormVersionError("Wersja nie należy do tego formularza.")
            migrate_submissions = request.form.get("migrate_submissions") == "1"
            if migrate_submissions and version.status == FORM_VERSION_PUBLISHED:
                if service.resolve_published(db, form.id).id != version.id:
                    raise FormVersionError("Migracja wymaga aktualnej wersji opublikowanej.")
            elif not migrate_submissions and version.status == FORM_VERSION_DRAFT:
                service.publish(
                    db,
                    form,
                    version,
                    actor_id=g.admin_user.id,
                    change_summary=str(request.form.get("change_summary") or "").strip(),
                    synchronize_submissions=False,
                )
            else:
                raise FormVersionError("Można opublikować wyłącznie wersję roboczą tego formularza.")
            published_label = version.version_label
            published_form_id = form.id
            published_version_id = version.id
            db.commit()
        except FormVersionValidationError as exc:
            db.rollback()
            for error in exc.errors:
                flash(error, "error")
            return redirect(url_for("admin.form_versions", form_id=form.id))
        except FormVersionError as exc:
            db.rollback()
            flash(str(exc), "error")
            return redirect(url_for("admin.form_versions", form_id=form.id))
    if migrate_submissions:
        try:
            migrated = service.synchronize_published_submissions(
                db_session_factory(), published_form_id, published_version_id,
                actor_id=g.admin_user.id, max_batches=1)
        except Exception:
            current_app.logger.exception("Nie udało się przenieść zgłoszeń do wersji %s", published_version_id)
            flash("Nie udało się przenieść zgłoszeń. Sprawdź diagnostykę i ponów operację.", "error")
            return redirect(url_for("admin.form_versions", form_id=form_id))
        from services.form_version_service import schedule_version_sync
        schedule_version_sync(current_app._get_current_object(), published_form_id, published_version_id,
                              actor_id=g.admin_user.id)
        flash(f"Rozpoczęto jawną migrację zgłoszeń do wersji {published_label}; przetworzono {migrated} w pierwszej partii.", "success")
    else:
        try:
            migrated = service.synchronize_published_submissions(
                db_session_factory(), published_form_id, published_version_id,
                actor_id=g.admin_user.id)
        except Exception:
            current_app.logger.exception("Nie udało się dostosować zgłoszeń do wersji %s", published_version_id)
            flash("Wersję opublikowano, lecz aktualizacja zgłoszeń wymaga ponowienia.", "error")
            return redirect(url_for("admin.form_versions", form_id=form_id))
        from services.form_version_service import schedule_version_sync
        schedule_version_sync(current_app._get_current_object(), published_form_id, published_version_id,
                              actor_id=g.admin_user.id, sync_submissions=False)
        flash(f"Opublikowano wersję {published_label}; zaktualizowano {migrated} zgłoszeń.", "success")
    return redirect(url_for("admin.form_versions", form_id=form_id))


@bp.post("/forms/<int:form_id>/versions/<int:version_id>/archive")
@login_required
def form_version_archive(form_id: int, version_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        version = db.get(FormVersion, version_id) or abort(404)
        try:
            if version.form_id != form.id:
                abort(404)
            current_app.extensions["services"].form_version_service.archive(db, version)
            db.commit()
        except FormVersionError as exc:
            db.rollback()
            flash(str(exc), "error")
    return redirect(url_for("admin.form_versions", form_id=form_id))


@bp.post("/forms/<int:form_id>/versions/<int:version_id>/delete")
@login_required
def form_version_delete(form_id: int, version_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        version = db.get(FormVersion, version_id) or abort(404)
        try:
            if version.form_id != form.id:
                abort(404)
            current_app.extensions["services"].form_version_service.delete_draft(db, version)
            db.commit()
            flash("Usunięto wersję roboczą.", "success")
        except FormVersionError as exc:
            db.rollback()
            flash(str(exc), "error")
    return redirect(url_for("admin.form_versions", form_id=form_id))


def _form_filter_date(value):
    try:
        return datetime.fromisoformat(str(value or "").strip()).date() if value else None
    except ValueError:
        return None


def _form_sort_value(form, field: str, counts: dict[str, int]):
    if field == "status":
        return int(bool(form.is_active))
    if field == "public":
        return int(bool(form.is_public))
    if field == "submission_count":
        return counts.get(form.slug, 0)
    value = getattr(form, field, "")
    if field == "created_at":
        return value or datetime.min
    if field in {"name", "slug"}:
        return str(value or "").casefold()
    return value or 0


def _form_pagination_urls(pagination: dict) -> dict[str, str]:
    values = request.args.to_dict(flat=True)
    result = {"previous": "", "next": ""}
    if pagination["has_previous"]:
        result["previous"] = url_for("admin.forms_list", **{**values, "page": pagination["page"] - 1})
    if pagination["has_next"]:
        result["next"] = url_for("admin.forms_list", **{**values, "page": pagination["page"] + 1})
    return result


def _form_sort_urls(current_sort: str, current_direction: str) -> dict[str, str]:
    result = {}
    for field in ("name", "slug", "sort_order", "status", "public", "submission_count", "created_at"):
        values = request.args.to_dict(flat=True)
        values.pop("page", None)
        values["sort"] = field
        values["direction"] = "desc" if current_sort == field and current_direction == "asc" else "asc"
        result[field] = url_for("admin.forms_list", **values)
    return result


@bp.post("/forms/<int:form_id>/delete")
@login_required
@permission_required("can_manage_site")
def form_delete(form_id: int):
    with db_session_factory()() as db:
        form = db.get(Form, form_id) or abort(404)
        submissions_count = db.execute(
            select(func.count(FormSubmission.id)).where(FormSubmission.form_slug == form.slug)
            .execution_options(include_deleted_submissions=True)
        ).scalar() or 0
        if submissions_count:
            flash("Nie można usunąć formularza, ponieważ istnieją powiązane zgłoszenia.", "error")
            return redirect(url_for("admin.forms_list"))
        try:
            db.delete(form)
            db.commit()
            flash("Formularz został usunięty z bazy danych.", "success")
        except Exception:
            db.rollback()
            current_app.logger.exception("Nie udało się usunąć formularza %s", form_id)
            flash(
                "Nie udało się usunąć formularza. Spróbuj ponownie albo skontaktuj się z administratorem technicznym.",
                "error",
            )
    return redirect(url_for("admin.forms_list"))


@bp.route("/forms/<int:form_id>/edit", methods=["GET", "POST"])
@login_required
def form_edit(form_id: int):
    with db_session_factory()() as db:
        requested_tab = request.form.get("active_tab") if request.method == "POST" else request.args.get("tab")
        active_tab = _normalize_form_editor_tab(requested_tab, g.admin_user.role)
        required_permission = "can_edit_workflow" if active_tab in {"workflow", "instructions"} else "can_edit_form"
        form = ensure_form_access(db, form_id, permission=required_permission)
        if request.method == "POST":
            lock_form_for_save(db, form)
        form.docx_cleanup_allowed = can_manage_form(db, g.admin_user, form.id)
        version_service = current_app.extensions["services"].form_version_service
        requested_version_id = _requested_editor_version_id()
        editable_version = version_service.editable_draft(
            db, form.id, version_id=requested_version_id
        )
        if version_service.has_versions(db, form.id) and not editable_version:
            if requested_version_id is not None:
                abort(409, description="Opublikowane i archiwalne wersje są tylko do odczytu. Najpierw utwórz wersję roboczą.")
            flash("Opublikowana konfiguracja jest niezmienna. Utwórz z niej nową wersję roboczą.", "info")
            return redirect(url_for("admin.form_versions", form_id=form.id))
        if editable_version:
            version_service.materialize_editor_mirror(db, form, editable_version)
        current_definition = deepcopy((editable_version.definition_json if editable_version else form.definition_json) or {})
        form.editor_revision = form_editor_revision(form, current_definition)
        if request.method == "POST" and form_editor_conflict(request.form, form.editor_revision):
            target = url_for("admin.form_edit", form_id=form.id, tab=active_tab,
                             form_version_id=editable_version.id if editable_version else None)
            db.rollback()
            flash(EDITOR_CONFLICT_MESSAGE, "error")
            return redirect(target)
        form.workflow_editor_definition = current_definition
        form.qualification_fields = current_app.extensions["services"].qualification_condition_service.field_catalog(current_definition)
        form.editable_version_id = editable_version.id if editable_version else None
        form.editable_version_label = editable_version.version_label if editable_version else ""
        form.workflow_editor_fields = (
            (editable_version.definition_json if editable_version else form.definition_json) or {}
        ).get("fields", [])
        form.workflow_editor_documents = current_app.extensions["services"].form_config_service.normalize_form_config(
            (editable_version.definition_json if editable_version else form.definition_json) or {}
        ).get("documents", [])
        form.workflow_ids_locked = bool(
            db.execute(select(func.count(FormSubmission.id)).where(FormSubmission.form_slug == form.slug)
                       .execution_options(include_deleted_submissions=True)).scalar()
        )
        users = db.execute(select(User).order_by(User.email)).scalars().all()
        logos = list_selectable_logos(db, g.admin_user, form.logo_id)
        if form.project_logo_id and all(item.id != form.project_logo_id for item in logos):
            project_logo = db.get(Logo, form.project_logo_id)
            if project_logo:
                logos.append(project_logo)
        instruction_statuses = instruction_status_options()
        email_service = current_app.extensions["services"].form_email_settings_service

        def email_settings(definition, *, errors=None, rejected=False):
            return email_service.build_view(
                db, form, definition, current_app.config,
                can_manage_system_mail=has_permission(db, "can_manage_site"),
                form_data=request.form if rejected else None,
                errors=errors,
            )

        if request.method == "POST":
            training_catalog_actions: list[dict] = []
            try:
                instruction_config = _instruction_config_from_admin_form(
                    request.form,
                    existing=form.user_instruction_config,
                    workflow=current_definition.get("workflow") or {},
                    allow_advanced_json=g.admin_user.role == ROLE_SUPER_ADMIN,
                )
                updated_definition = build_form_definition_from_admin_form(
                    current_definition,
                    request.form,
                    allow_advanced_json=g.admin_user.role == ROLE_SUPER_ADMIN,
                )
                current_notification = current_app.extensions["services"].form_config_service.normalize_form_config(
                    current_definition
                ).get("new_submission_notification")
                mail_settings_changed = (
                    updated_definition.get("new_submission_notification") != current_notification
                    or (updated_definition.get("system_mail_disabled") is True)
                    != (current_definition.get("system_mail_disabled") is True)
                )
                appearance_changed = updated_definition.get("logo_width_px") != current_definition.get("logo_width_px")
                mail_settings_changed = (
                    mail_settings_changed
                    or current_app.extensions["services"].mail_settings_service.form_settings_changed(form, request.form)
                )
                if (mail_settings_changed or appearance_changed) and not current_app.extensions["services"].permission_service.has_permission(
                    db, g.admin_user, "can_edit_form", form=form,
                ):
                    abort(403)
                current_training_field = TrainingCatalogService.get_training_field(
                    current_definition
                )
                updated_training_settings = TrainingCatalogService.get_training_field(
                    updated_definition
                )
                if current_training_field is not None and updated_training_settings is not None:
                    updated_training_settings["catalog"] = deepcopy(
                        current_training_field.get("catalog") or []
                    )
                    TrainingCatalogService._replace_training_field(
                        updated_definition,
                        updated_training_settings,
                    )
                training_catalog_changed = (
                    get_declaration_training_field(current_definition)
                    != get_declaration_training_field(updated_definition)
                )
                updated_workflow = updated_definition.get("workflow") or {}
                if updated_workflow.get("requires_declaration") and updated_workflow.get("declaration_template_source") == "builder":
                    declaration_builder_errors = validate_document_builder_document(
                        updated_workflow.get("declaration_builder_document"),
                        active_fields_for_form(db, form.id),
                        "declaration",
                        form_definition=updated_definition,
                    )
                    if declaration_builder_errors:
                        raise ValueError("Nie można aktywować szablonu deklaracji. " + " ".join(error.message for error in declaration_builder_errors))
                if updated_workflow.get("requires_contract") and updated_workflow.get("contract_template_source") == "builder":
                    builder_errors = validate_agreement_builder_document(
                        updated_workflow.get("contract_builder_document"),
                        active_fields_for_form(db, form.id),
                    )
                    if builder_errors:
                        raise ValueError("Nie można aktywować szablonu. " + " ".join(error.message for error in builder_errors))
                used_training_ids = _used_training_ids_for_form(db, form.slug)
                removed_ids = request.form.getlist("training_removed_id")
                removed_reasons = request.form.getlist(
                    "training_removed_reason"
                )
                reason_by_id = {
                    str(training_id): str(reason).strip()
                    for training_id, reason in zip(
                        request.form.getlist("training_item_id"),
                        request.form.getlist("training_item_change_reason"),
                    )
                    if str(training_id).strip() and str(reason).strip()
                }
                reason_by_id.update({
                    str(training_id): str(
                        removed_reasons[index]
                        if index < len(removed_reasons)
                        else ""
                    ).strip()
                    for index, training_id in enumerate(removed_ids)
                    if str(training_id).strip()
                })
                (
                    updated_definition,
                    training_catalog_actions,
                ) = TrainingCatalogService().reconcile_definition(
                    current_definition,
                    updated_definition,
                    used_training_ids=used_training_ids,
                    removal_reasons=reason_by_id,
                    actor_id=g.admin_user.id,
                )
                if (
                    training_catalog_changed
                    and not current_app.extensions["services"].permission_service.has_permission(
                        db,
                        g.admin_user,
                        "can_edit_form",
                        form=form,
                    )
                ):
                    abort(403)
                updated_definition.pop("user_instruction", None)
                updated_definition.pop("user_instruction_config", None)
            except HTTPException:
                raise
            except Exception as exc:
                updated_definition = normalize_admin_form_definition(current_definition)
                validation_errors = [str(exc) or "Niepoprawne dane formularza."]
                email_errors = email_service.field_errors(validation_errors)
                active_tab = "emails" if email_errors else _tab_for_form_error(
                    validation_errors, active_tab, request.form)
                assigned_user_ids = {permission.user_id for permission in form.permissions}
                fields = active_fields_for_form(db, form.id)
                workflow_context = _workflow_editor_context(
                    updated_definition.get("workflow") or {},
                    workflow_json=request.form.get("workflow_json"),
                    instruction_config=form.user_instruction_config,
                )
                return render_template(
                    "admin/forms/edit.html",
                    form=form,
                    fields=fields,
                    users=users,
                    assigned_user_ids=assigned_user_ids,
                    logos=logos,
                    training_field=get_declaration_training_field(updated_definition),
                    trigger_descriptions=TRIGGER_DESCRIPTIONS,
                    instruction_statuses=instruction_statuses,
                    validation_errors=validation_errors,
                    active_tab=active_tab,
                    email_settings=email_settings(updated_definition, errors=email_errors, rejected=True),
                    **workflow_context,
                ), 400
            validation_errors = validate_admin_form_config(
                updated_definition,
                validate_visual_workflow=bool(
                    request.form.get("workflow_builder_json")
                    or request.form.get("workflow_use_advanced_json") == "on"
                ),
                mail_sending_enabled=request.form.get("mail_mode", form.mail_mode) != "disabled",
            )
            email_errors = email_service.field_errors(validation_errors)
            delivery_errors = email_service.validate_delivery(
                form, request.form, tab_is_active=active_tab == "emails")
            only_email_errors = len(email_errors) == len(validation_errors)
            email_errors.update(delivery_errors)
            validation_errors.extend(delivery_errors.values())
            if validation_errors:
                active_tab = "emails" if only_email_errors else _tab_for_form_error(
                    validation_errors, active_tab, request.form)
                form.workflow_editor_definition = updated_definition
                form.qualification_fields = current_app.extensions["services"].qualification_condition_service.field_catalog(updated_definition)
                flash(
                    "Nie zapisano ustawień e-mail. Popraw oznaczone pola."
                    if only_email_errors
                    else "Nie można zapisać workflow: " + " ".join(validation_errors),
                    "error",
                )
                assigned_user_ids = {permission.user_id for permission in form.permissions}
                fields = active_fields_for_form(db, form.id)
                return render_template(
                    "admin/forms/edit.html",
                    form=form,
                    fields=fields,
                    users=users,
                    assigned_user_ids=assigned_user_ids,
                    logos=logos,
                    training_field=get_declaration_training_field(updated_definition),
                    trigger_descriptions=TRIGGER_DESCRIPTIONS,
                    instruction_statuses=instruction_statuses,
                    validation_errors=validation_errors,
                    active_tab=active_tab,
                    email_settings=email_settings(updated_definition, errors=email_errors, rejected=True),
                    **_workflow_editor_context(
                        updated_definition.get("workflow") or {}, instruction_config=instruction_config
                    ),
                ), 400
            form.name = request.form.get("name", "").strip() or form.name
            form.title = request.form.get("title", "").strip() or form.title
            new_slug = normalize_slug(request.form.get("slug", form.slug))
            if editable_version and new_slug != form.slug:
                abort(409, description="Adres opublikowanego formularza jest stały podczas edycji wersji roboczej.")
            if new_slug != form.slug and db.scalar(
                select(func.count(FormSubmission.id))
                .where(FormSubmission.form_slug.in_([form.slug, new_slug]))
                .execution_options(include_deleted_submissions=True)
            ):
                # Zgłoszenia są powiązane ze slugiem: zmiana osierociłaby je albo przypisała innemu formularzowi.
                abort(409, description="Nie można zmienić adresu formularza, do którego są przypisane zgłoszenia.")
            if new_slug != form.slug and db.execute(select(Form).where(Form.slug == new_slug)).scalar_one_or_none():
                flash("Formularz o takim slugu już istnieje.", "error")
                assigned_user_ids = {permission.user_id for permission in form.permissions}
                fields = active_fields_for_form(db, form.id)
                return render_template(
                    "admin/forms/edit.html",
                    form=form,
                    fields=fields,
                    users=users,
                    assigned_user_ids=assigned_user_ids,
                    logos=logos,
                    training_field=get_declaration_training_field(current_definition),
                    instruction_statuses=instruction_statuses,
                    validation_errors=[],
                    active_tab="basic",
                    email_settings=email_settings(updated_definition, rejected=True),
                    trigger_descriptions=TRIGGER_DESCRIPTIONS,
                    **_workflow_editor_context(
                        current_definition.get("workflow") or {},
                        instruction_config=form.user_instruction_config,
                    ),
                ), 400
            form.user_instruction = instruction_config["description"] or None
            form.user_instruction_config = instruction_config
            form.slug = new_slug
            form.description = sanitize_form_description_html(request.form.get("description", ""))
            updated_definition["description"] = form.description
            if not editable_version:
                apply_form_access_mode(form, request.form.get("access_mode"))
            form.label_text = request.form.get("label_text", "").strip()
            form.label_variant = request.form.get("label_variant", "").strip() or "project"
            form.label_color = request.form.get("label_color", "").strip() or "#b38d45"
            form.label_background = request.form.get("label_background", "").strip() or "#f7f3ec"
            logo_alignment = request.form.get("logo_alignment", "left").strip()
            form.logo_alignment = logo_alignment if logo_alignment in LOGO_ALIGNMENTS else "left"
            form.sort_order = parse_int(request.form.get("sort_order"), 0)
            current_app.extensions["services"].mail_settings_service.update_form(form, request.form)
            form.definition_json = (
                version_service.with_operational_catalog(form, updated_definition)
                if editable_version else updated_definition
            )
            occupied_counts = TrainingAvailabilityService(
                current_app.extensions["services"].submission_repository
            ).occupied_counts(form_slug=form.slug)
            overbooked = []
            updated_training_field = TrainingCatalogService.get_training_field(updated_definition)
            for training in (updated_training_field or {}).get("catalog") or []:
                capacity = training.get("capacity")
                occupied = int(occupied_counts.get(str(training.get("id") or ""), 0))
                if capacity is not None and int(capacity) < occupied:
                    overbooked.append(
                        f"{training.get('name') or training.get('id')}: limit {capacity}, zajęte {occupied}"
                    )
            if editable_version or (g.admin_user.role == ROLE_SUPER_ADMIN and request.form.get("use_form_definition_json") == "on"):
                # The next snapshot reads FormField. Refresh that editor mirror
                # from the validated draft, including remapped stage availability.
                sync_form_fields(db, form, updated_definition)
            selected_logo_id = parse_optional_int(request.form.get("logo_id"))
            if selected_logo_id and not can_select_logo(db, g.admin_user, selected_logo_id):
                abort(403)
            form.logo_id = selected_logo_id
            selected_project_logo_id = parse_optional_int(request.form.get("project_logo_id"))
            if selected_project_logo_id and not can_select_logo(db, g.admin_user, selected_project_logo_id):
                abort(403)
            form.project_logo_id = selected_project_logo_id
            if "regulation_confidential_present" in request.form:
                confidential = request.form.get("regulation_is_confidential") == "on"
                if confidential != form.regulation_is_confidential:
                    form.regulation_is_confidential = confidential
                    current_app.logger.info(
                        "form_regulation_confidentiality_changed form_id=%s confidential=%s user_id=%s",
                        form.id, confidential, g.admin_user.id)
            uploaded_regulation = request.files.get("regulation_file")
            if uploaded_regulation and uploaded_regulation.filename:
                try:
                    metadata = save_document_upload(
                        temp_dir=current_app.config["TEMP_DIR"],
                        uploaded_filename=uploaded_regulation.filename,
                        uploaded_bytes=uploaded_regulation.read(),
                        uploaded_mimetype=uploaded_regulation.mimetype,
                    )
                except UploadValidationError as exc:
                    flash(str(exc), "error")
                    assigned_user_ids = {permission.user_id for permission in form.permissions}
                    fields = active_fields_for_form(db, form.id)
                    return render_template(
                        "admin/forms/edit.html",
                        form=form,
                        fields=fields,
                        users=users,
                        assigned_user_ids=assigned_user_ids,
                        logos=logos,
                        training_field=get_declaration_training_field(current_definition),
                        trigger_descriptions=TRIGGER_DESCRIPTIONS,
                        instruction_statuses=instruction_statuses,
                        validation_errors=[],
                        active_tab="documents",
                        email_settings=email_settings(updated_definition, rejected=True),
                        **_workflow_editor_context(
                            current_definition.get("workflow") or {},
                            instruction_config=form.user_instruction_config,
                        ),
                    ), 400
                regulation = form.regulation or FormRegulation(form_id=form.id, original_filename="", storage_path="", mime_type="")
                update_form_regulation_from_upload(regulation, metadata, uploaded_by_user_id=g.admin_user.id)
                db.add(regulation)
                db.flush()
                current_app.extensions["services"].compliance_service.stage_regulation_version(
                    db,
                    form,
                    regulation,
                    actor_id=g.admin_user.id,
                )
            _sync_editable_form_version(db, form)
            db.commit()
            _audit_training_catalog_actions(
                form.slug,
                training_catalog_actions,
            )
            flash("Formularz został zapisany.", "success")
            session["form_saved_notice"] = form.id
            if overbooked:
                flash(
                    "Limit miejsc jest niższy od liczby istniejących rezerwacji (nowe zapisy są zablokowane): "
                    + "; ".join(overbooked)
                    + ". Istniejący uczestnicy pozostali bez zmian.",
                    "warning",
                )
            return redirect(url_for(
                "admin.form_edit",
                form_id=form.id,
                tab=active_tab,
                form_version_id=editable_version.id if editable_version else None,
            ))
        assigned_user_ids = {permission.user_id for permission in form.permissions}
        fields = active_fields_for_form(db, form.id)
        form.definition_json = version_service.with_operational_catalog(
            form, normalize_admin_form_definition(current_definition)
        ) if editable_version else normalize_admin_form_definition(current_definition)
        return render_template(
            "admin/forms/edit.html",
            form=form,
            fields=fields,
            users=users,
            assigned_user_ids=assigned_user_ids,
            logos=logos,
            training_field=get_declaration_training_field(current_definition),
            training_occupancy=TrainingAvailabilityService(
                current_app.extensions["services"].submission_repository
            ).occupied_counts(form_slug=form.slug),
            trigger_descriptions=TRIGGER_DESCRIPTIONS,
            instruction_statuses=instruction_statuses,
            validation_errors=[],
            active_tab=active_tab,
            email_settings=email_settings(current_definition),
            just_saved=session.pop("form_saved_notice", None) == form.id,
            **_workflow_editor_context(
                current_definition.get("workflow") or {},
                instruction_config=form.user_instruction_config,
                draft_definition=current_definition if active_tab == "workflow" else None,
            ),
            **_agreement_docx_editor_context(form, fields),
            **_declaration_editor_context(form, fields),
        )


@bp.post("/forms/<int:form_id>/declaration-template/docx")
@login_required
def declaration_docx_template_upload(form_id: int):
    uploaded = request.files.get("declaration_docx_template")
    if not uploaded or not uploaded.filename:
        flash("Wybierz plik DOCX z szablonem deklaracji.", "error")
        return redirect(
            _form_editor_url(
                form_id,
                tab="declaration",
                version_id=None,
            )
        )
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        editable_version = _editable_form_version(db, form)
        fields = active_fields_for_form(db, form.id)
        definition = deepcopy(form.definition_json or {})
        try:
            metadata = current_app.extensions["services"].agreement_docx_template_service.upload(
                form_slug=form.slug,
                filename=uploaded.filename,
                content=uploaded.read(),
                fields=fields,
                uploaded_by_user_id=g.admin_user.id,
                document_type="declaration",
                form_definition=definition,
                version_key=f"{editable_version.version_major}-{editable_version.version_minor}-{editable_version.id}" if editable_version else None,
            )
        except (DocxTemplateParseError, ValueError) as exc:
            flash(str(exc), "error")
            return redirect(
    _form_editor_url(
        form.id,
        tab="declaration",
        version_id=editable_version.id if editable_version else None,
    )
)
        workflow = dict(definition.get("workflow") or {})
        imported_builder = metadata.pop("builder_document", None)
        workflow["declaration_docx_template"] = metadata
        if imported_builder:
            workflow["declaration_builder_document"] = normalize_document_builder_document(imported_builder, "declaration")
        workflow["declaration_template_source"] = "docx"
        workflow["managed_documents"] = True
        definition["workflow"] = workflow
        form.definition_json = definition
        _sync_editable_form_version(db, form)
        db.commit()
        if metadata["unknown_variables"]:
            flash("DOCX zapisano, ale wymaga poprawy nieznanych zmiennych: " + ", ".join(metadata["unknown_variables"]), "warning")
        else:
            flash("Szablon DOCX zapisano i ustawiono jako aktywne źródło deklaracji.", "success")
        return redirect(
        _form_editor_url(
            form.id,
            tab="declaration",
            version_id=editable_version.id if editable_version else None,
        )
    )


@bp.post("/forms/<int:form_id>/declaration-template/builder")
@login_required
def declaration_builder_save(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        _editable_form_version(db, form)
        conflict = _builder_conflict_response(db, form, "declaration_builder_updated_at")
        if conflict:
            return conflict
        fields = active_fields_for_form(db, form.id)
        try:
            document = _builder_document_from_request("declaration")
        except ValueError as exc:
            return jsonify({"ok": False, "errors": [{"path": "blocks", "message": str(exc)}]}), 422
        errors = validate_document_builder_document(
            document,
            fields,
            "declaration",
            form_definition=form.definition_json or {},
        )
        if errors:
            return jsonify({"ok": False, "errors": [error.as_dict() for error in errors]}), 422
        action = str(request.form.get("action") or "draft").strip().casefold()
        definition = deepcopy(form.definition_json or {})
        workflow = dict(definition.get("workflow") or {})
        if workflow.get("declaration_template_source") == "builder" and not workflow.get("declaration_builder_active_document"):
            workflow["declaration_builder_active_document"] = normalize_document_builder_document(
                workflow.get("declaration_builder_document") or default_document_builder_document("declaration"),
                "declaration",
            )
        workflow["declaration_builder_document"] = document
        workflow["declaration_builder_updated_at"] = datetime.now().astimezone().isoformat()
        workflow["declaration_builder_updated_by"] = g.admin_user.id
        workflow["declaration_builder_status"] = "active" if action == "activate" else "draft"
        if action == "activate":
            workflow["declaration_builder_active_document"] = document
            workflow["declaration_template_source"] = "builder"
            workflow["declaration_template_updated_at"] = workflow["declaration_builder_updated_at"]
            workflow["declaration_template_updated_by"] = g.admin_user.id
            workflow["declaration_template_updated_source"] = "builder"
            workflow["managed_documents"] = True
        definition["workflow"] = workflow
        form.definition_json = definition
        _sync_editable_form_version(db, form)
        db.commit()
        return jsonify({
            "ok": True,
            "status": workflow["declaration_builder_status"],
            "activation": builder_activation_state(
                workflow.get("declaration_template_source"), workflow.get("declaration_builder_active_document"), document, "declaration"),
            "updated_at": workflow["declaration_builder_updated_at"],
            "message": "Kreator zapisano jako aktywny szablon." if action == "activate" else "Wersja robocza kreatora została zapisana.",
        })


@bp.get("/forms/<int:form_id>/documents/declaration/builder")
@login_required
def declaration_builder_view(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        fields = active_fields_for_form(db, form.id)
        form.definition_json = normalize_admin_form_definition(form.definition_json or {})
        workflow = (form.definition_json or {}).get("workflow") or {}
        context = _declaration_editor_context(form, fields)
        return render_template(
            "admin/documents/document_builder.html",
            form=form,
            workflow=workflow,
            document_builder_standalone=True,
            document_builder_type="declaration",
            document_builder_title="Deklaracja",
            document_builder_description="Jedna deklaracja odpowiada jednemu zgłoszeniu i nie zawiera danych szkoleń.",
            document_builder_document=context["declaration_builder_document"],
            document_builder_updated_at=context["declaration_builder_updated_at"],
            document_builder_is_new=context["declaration_builder_is_new"],
            document_builder_variables=context["declaration_builder_variables"],
            document_builder_submissions=context["declaration_preview_submissions"],
            document_builder_can_show_html=context["declaration_builder_can_show_html"],
            document_builder_known_variables=builder_known_variables(fields, "declaration", form_definition=form.definition_json or {}),
            document_builder_activation=builder_activation_state(
                workflow.get("declaration_template_source"), workflow.get("declaration_builder_active_document"),
                workflow.get("declaration_builder_document"), "declaration"),
            document_builder_readonly=_builder_is_readonly(db, form),
            document_docx_metadata=context["declaration_docx_metadata"],
            document_builder_save_url=url_for("admin.declaration_builder_save", form_id=form.id),
            document_builder_preview_url=url_for("admin.declaration_template_preview", form_id=form.id),
            document_builder_pdf_url=url_for("admin.declaration_template_example_pdf", form_id=form.id),
            document_builder_import_url=url_for("admin.declaration_docx_import_builder", form_id=form.id),
        )


@bp.post("/forms/<int:form_id>/declaration-template/docx/import-builder")
@login_required
def declaration_docx_import_builder(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        editable_version = _editable_form_version(db, form)
        definition = deepcopy(form.definition_json or {})
        workflow = dict(definition.get("workflow") or {})
        metadata = workflow.get("declaration_docx_template") or {}
        try:
            parsed = current_app.extensions["services"].agreement_docx_template_service.parse_stored_template(metadata)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(
    _form_editor_url(
        form.id,
        tab="declaration",
        version_id=editable_version.id if editable_version else None,
    )
)
        document = normalize_document_builder_document(parsed.builder_document or {}, "declaration")
        if not document.get("blocks"):
            flash("Tego szablonu DOCX nie można przekonwertować do kreatora.", "error")
            return redirect(
    _form_editor_url(
        form.id,
        tab="declaration",
        version_id=editable_version.id if editable_version else None,
    )
)
        errors = validate_document_builder_document(
            document,
            active_fields_for_form(db, form.id),
            "declaration",
            form_definition=definition,
        )
        if errors:
            flash("Import DOCX wymaga poprawy: " + " ".join(error.message for error in errors), "warning")
        workflow["declaration_builder_document"] = document
        workflow["declaration_builder_status"] = "draft"
        workflow["declaration_builder_updated_at"] = datetime.now().astimezone().isoformat()
        workflow["declaration_builder_updated_by"] = g.admin_user.id
        definition["workflow"] = workflow
        form.definition_json = definition
        _sync_editable_form_version(db, form)
        db.commit()
        flash("Szablon Word zaimportowano do wersji roboczej kreatora deklaracji.", "success")
        return redirect(
    _form_editor_url(
        form.id,
        tab="declaration",
        version_id=editable_version.id if editable_version else None,
    )
)


@bp.get("/forms/<int:form_id>/declaration-template/docx")
@login_required
def declaration_docx_template_download(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        metadata = ((form.definition_json or {}).get("workflow") or {}).get("declaration_docx_template") or {}
        try:
            content = current_app.extensions["services"].agreement_docx_template_service.download(metadata)
        except Exception:
            abort(404)
        return send_file(BytesIO(content), mimetype=metadata.get("mime_type"), as_attachment=True, download_name=metadata.get("original_filename") or "szablon-deklaracji.docx")


def _queue_docx_template_deletion(workflow: dict, metadata: dict) -> None:
    path = str(metadata.get("storage_path") or "").strip()
    if path:
        pending = list(workflow.get("_docx_delete_pending") or [])
        if path not in pending:
            pending.append(path)
        workflow["_docx_delete_pending"] = pending


def _cleanup_deleted_docx_templates(db, form: Form) -> bool:
    paths = list(((form.definition_json or {}).get("workflow") or {}).get("_docx_delete_pending") or [])
    if not paths:
        return True
    service = current_app.extensions["services"].agreement_docx_template_service
    try:
        prefix = f"{service.storage.output_dir.rstrip('/')}/{form.slug}/templates/"
        if any(
            not path.startswith(prefix) or ".." in PurePosixPath(path).parts or "\\" in path
            for path in paths
        ):
            current_app.logger.error("Nieprawidłowa ścieżka usuwanego szablonu DOCX formularza %s.", form.id)
            return False
        definitions = [form.definition_json or {}]
        definitions.extend(db.execute(select(FormVersion.definition_json).where(
            FormVersion.form_id == form.id,
        )).scalars().all())
        if any(
            str(((((definition or {}).get("workflow") or {}).get(key) or {}).get("storage_path")) or "") in paths
            for definition in definitions
            for key in ("contract_docx_template", "declaration_docx_template")
        ):
            current_app.logger.warning("Szablon DOCX nadal jest wskazywany przez wersję formularza %s.", form.id)
            return False
        # Legacy submissions can still be rendering a template loaded before the DB commit.
        if db.scalar(select(func.count(FormSubmission.id)).where(
            FormSubmission.form_slug == form.slug, FormSubmission.form_version_id.is_(None),
        ).execution_options(include_deleted_submissions=True)):
            return False
        for path in paths:
            service.delete({"storage_path": path})
        lock_form_seats(db, form.slug)
        definition = deepcopy(form.definition_json or {})
        workflow = dict(definition.get("workflow") or {})
        remaining = [path for path in workflow.get("_docx_delete_pending") or [] if path not in paths]
        if remaining:
            workflow["_docx_delete_pending"] = remaining
        else:
            workflow.pop("_docx_delete_pending", None)
        definition["workflow"] = workflow
        form.definition_json = definition
        db.commit()
        return True
    except Exception:
        db.rollback()
        current_app.logger.warning("Nie udało się dokończyć usuwania szablonu DOCX formularza %s.", form.id, exc_info=True)
        return False


@bp.post("/forms/<int:form_id>/docx-template/cleanup-retry")
@login_required
def docx_template_cleanup_retry(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        cleanup_ok = _cleanup_deleted_docx_templates(db, form)
        flash(
            "Zakończono sprzątanie usuniętych szablonów DOCX."
            if cleanup_ok else "Pliki DOCX pozostają oczekujące na bezpieczne usunięcie.",
            "success" if cleanup_ok else "warning",
        )
        return redirect(_form_editor_url(form.id, tab="agreement"))


@bp.post("/forms/<int:form_id>/declaration-template/docx/delete")
@login_required
def declaration_docx_template_delete(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        editable_version = _editable_form_version(db, form)
        definition = deepcopy(form.definition_json or {})
        workflow = dict(definition.get("workflow") or {})
        if editable_version is None:
            _queue_docx_template_deletion(workflow, workflow.get("declaration_docx_template") or {})
        workflow.pop("declaration_docx_template", None)
        workflow["declaration_template_source"] = "builder" if workflow.get("declaration_builder_active_document") else "html"
        definition["workflow"] = workflow
        form.definition_json = definition
        _sync_editable_form_version(db, form)
        db.commit()
        cleanup_ok = editable_version is not None or _cleanup_deleted_docx_templates(db, form)
        flash(
            "Szablon DOCX deklaracji został usunięty."
            if cleanup_ok else "Szablon usunięto z konfiguracji; usunięcie pliku oczekuje na ponowienie.",
            "success" if cleanup_ok else "warning",
        )
        return redirect(
    _form_editor_url(
        form.id,
        tab="declaration",
        version_id=editable_version.id if editable_version else None,
    )
)


@bp.get("/forms/<int:form_id>/declaration-template/docx/sample")
@bp.get("/forms/<int:form_id>/documents/declaration/example.docx")
@login_required
def declaration_docx_template_sample(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        content = current_app.extensions["services"].agreement_docx_template_service.sample_docx(
            active_fields_for_form(db, form.id), document_type="declaration"
        )
        return send_file(BytesIO(content), mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document", as_attachment=True, download_name="przykladowy-szablon-deklaracji.docx")


@bp.route("/forms/<int:form_id>/documents/declaration/preview", methods=["GET", "POST"])
@login_required
def declaration_template_preview(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        fields = active_fields_for_form(db, form.id)
        try:
            template_html, context = _declaration_preview_material(form, fields)
            return jsonify({"ok": True, "html": render_document_html(current_app._get_current_object(), template_html, context)})
        except AgreementPreviewError as exc:
            return _document_preview_error_response(form, "declaration", exc)
        except SecurityError:
            return _document_preview_error_response(form, "declaration", _forbidden_template_error())
        except UndefinedError as exc:
            missing = _undefined_variable_name(exc)
            return _document_preview_error_response(form, "declaration", AgreementPreviewError(_missing_variables_message([missing] if missing else []), reason="missing_context_variables", missing_variables=[missing] if missing else []))


@bp.route("/forms/<int:form_id>/documents/declaration/example.pdf", methods=["GET", "POST"])
@login_required
def declaration_template_example_pdf(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        fields = active_fields_for_form(db, form.id)
        try:
            template_html, context = _declaration_preview_material(form, fields)
            pdf = current_app.extensions["services"].document_service.pdf_render_service.render_document_pdf_bytes(
                app=current_app._get_current_object(), template_name="declaration_template.html", template_html=template_html, context=context
            )
        except AgreementPreviewError as exc:
            return _document_preview_error_response(form, "declaration", exc)
        return send_file(BytesIO(pdf), mimetype="application/pdf", as_attachment=True, download_name=f"przykladowa_deklaracja_{form.slug}.pdf")


@bp.post("/forms/<int:form_id>/agreement-template/docx")
@login_required
def agreement_docx_template_upload(form_id: int):
    uploaded = request.files.get("agreement_docx_template")
    if not uploaded or not uploaded.filename:
        flash("Wybierz plik DOCX z szablonem umowy.", "error")
        return redirect(
    _form_editor_url(
        form_id,
        tab="agreement",
        version_id=None,
    )
)
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        editable_version = _editable_form_version(
    db,
    form,
    materialize=True,
)
        fields = active_fields_for_form(db, form.id)
        try:
            metadata = current_app.extensions["services"].agreement_docx_template_service.upload(
                form_slug=form.slug,
                filename=uploaded.filename,
                content=uploaded.read(),
                fields=fields,
                uploaded_by_user_id=g.admin_user.id,
                version_key=f"{editable_version.version_major}-{editable_version.version_minor}-{editable_version.id}" if editable_version else None,
            )
        except (DocxTemplateParseError, ValueError) as exc:
            flash(str(exc), "error")
            return redirect(
    _form_editor_url(
        form.id,
        tab="agreement",
        version_id=editable_version.id if editable_version else None,
    )
)
        definition = deepcopy(form.definition_json or {})
        workflow = dict(definition.get("workflow") or {})
        imported_builder = metadata.pop("builder_document", None)
        workflow["contract_docx_template"] = metadata
        if imported_builder:
            workflow["contract_builder_document"] = imported_builder
        workflow["contract_template_source"] = "docx"
        workflow["managed_documents"] = True
        definition["workflow"] = workflow
        form.definition_json = definition
        _sync_editable_form_version(db, form)
        db.commit()
        if metadata["unknown_variables"]:
            flash("DOCX zapisano, ale wymaga poprawy nieznanych zmiennych: " + ", ".join(metadata["unknown_variables"]), "warning")
        else:
            flash("Szablon DOCX zapisano i ustawiono jako aktywne źródło umowy.", "success")
        return redirect(
    _form_editor_url(
        form.id,
        tab="agreement",
        version_id=editable_version.id if editable_version else None,
    )
)


@bp.post("/forms/<int:form_id>/agreement-template/builder")
@login_required
def agreement_builder_save(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        _editable_form_version(db, form)
        conflict = _builder_conflict_response(db, form, "contract_builder_updated_at")
        if conflict:
            return conflict
        fields = active_fields_for_form(db, form.id)
        try:
            document = _builder_document_from_request()
        except ValueError as exc:
            return jsonify({"ok": False, "errors": [{"path": "blocks", "message": str(exc)}]}), 422
        errors = validate_agreement_builder_document(document, fields)
        if errors:
            return jsonify({"ok": False, "errors": [error.as_dict() for error in errors]}), 422

        action = str(request.form.get("action") or "draft").strip().casefold()
        definition = deepcopy(form.definition_json or {})
        workflow = dict(definition.get("workflow") or {})
        if workflow.get("contract_template_source") == "builder" and not workflow.get("contract_builder_active_document"):
            workflow["contract_builder_active_document"] = normalize_agreement_builder_document(
                workflow.get("contract_builder_document") or default_agreement_builder_document()
            )
        workflow["contract_builder_document"] = document
        workflow["contract_builder_updated_at"] = datetime.now().astimezone().isoformat()
        workflow["contract_builder_updated_by"] = g.admin_user.id
        workflow["contract_builder_status"] = "active" if action == "activate" else "draft"
        if action == "activate":
            workflow["contract_builder_active_document"] = document
            workflow["contract_template_source"] = "builder"
            workflow["contract_template_updated_at"] = workflow["contract_builder_updated_at"]
            workflow["contract_template_updated_by"] = g.admin_user.id
            workflow["contract_template_updated_source"] = "builder"
            workflow["managed_documents"] = True
        definition["workflow"] = workflow
        form.definition_json = definition
        _sync_editable_form_version(db, form)
        db.commit()
        return jsonify({
            "ok": True,
            "status": workflow["contract_builder_status"],
            "activation": builder_activation_state(
                workflow.get("contract_template_source"), workflow.get("contract_builder_active_document"), document, "agreement"),
            "updated_at": workflow["contract_builder_updated_at"],
            "message": "Kreator zapisano jako aktywny szablon." if action == "activate" else "Wersja robocza kreatora została zapisana.",
        })


@bp.get("/forms/<int:form_id>/documents/agreement/builder")
@login_required
def agreement_builder_view(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        fields = active_fields_for_form(db, form.id)
        form.definition_json = normalize_admin_form_definition(form.definition_json or {})
        workflow = (form.definition_json or {}).get("workflow") or {}
        return render_template(
            "admin/documents/agreement_builder.html",
            form=form,
            workflow=workflow,
            agreement_builder_standalone=True,
            document_builder_readonly=_builder_is_readonly(db, form),
            **_agreement_docx_editor_context(form, fields),
        )


@bp.post("/forms/<int:form_id>/agreement-template/docx/import-builder")
@login_required
def agreement_docx_import_builder(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        editable_version = _editable_form_version(db, form, materialize=True)
        definition = deepcopy(form.definition_json or {})
        workflow = dict(definition.get("workflow") or {})
        metadata = workflow.get("contract_docx_template") or {}
        try:
            parsed = current_app.extensions["services"].agreement_docx_template_service.parse_stored_template(metadata)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(
    _form_editor_url(
        form.id,
        tab="agreement",
        version_id=editable_version.id if editable_version else None,
    )
)
        document = parsed.builder_document
        if not document:
            flash("Tego szablonu DOCX nie można przekonwertować do kreatora.", "error")
            return redirect(
                _form_editor_url(
                    form.id,
                    tab="agreement",
                    version_id=editable_version.id if editable_version else None,
                )
            )
        errors = validate_agreement_builder_document(document, active_fields_for_form(db, form.id))
        if errors:
            flash("Import DOCX wymaga poprawy: " + " ".join(error.message for error in errors), "warning")
        if workflow.get("contract_template_source") == "builder" and not workflow.get("contract_builder_active_document"):
            workflow["contract_builder_active_document"] = normalize_agreement_builder_document(
                workflow.get("contract_builder_document") or default_agreement_builder_document()
            )
        workflow["contract_builder_document"] = document
        workflow["contract_builder_status"] = "draft"
        workflow["contract_builder_updated_at"] = datetime.now().astimezone().isoformat()
        workflow["contract_builder_updated_by"] = g.admin_user.id
        definition["workflow"] = workflow
        form.definition_json = definition
        _sync_editable_form_version(db, form)
        db.commit()
        flash("Szablon Word zaimportowano do wersji roboczej kreatora.", "success")
        return redirect(
    _form_editor_url(
        form.id,
        tab="agreement",
        version_id=editable_version.id if editable_version else None,
    )
)


@bp.get("/forms/<int:form_id>/agreement-template/docx")
@login_required
def agreement_docx_template_download(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        metadata = ((form.definition_json or {}).get("workflow") or {}).get("contract_docx_template") or {}
        try:
            content = current_app.extensions["services"].agreement_docx_template_service.download(metadata)
        except Exception:
            current_app.logger.warning("Nie udało się pobrać szablonu DOCX formularza %s.", form.slug, exc_info=True)
            abort(404)
        return send_file(BytesIO(content), mimetype=metadata.get("mime_type"), as_attachment=True, download_name=metadata.get("original_filename") or "szablon-umowy.docx")


@bp.post("/forms/<int:form_id>/agreement-template/docx/delete")
@login_required
def agreement_docx_template_delete(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        editable_version = _editable_form_version(db, form)
        definition = deepcopy(form.definition_json or {})
        workflow = dict(definition.get("workflow") or {})
        metadata = workflow.get("contract_docx_template") or {}
        if editable_version is None:
            _queue_docx_template_deletion(workflow, metadata)
        workflow.pop("contract_docx_template", None)
        workflow["contract_template_source"] = "builder" if workflow.get("contract_builder_active_document") else "html"
        definition["workflow"] = workflow
        form.definition_json = definition
        _sync_editable_form_version(db, form)
        db.commit()
        cleanup_ok = editable_version is not None or _cleanup_deleted_docx_templates(db, form)
        flash(
            "Szablon DOCX został usunięty. Źródłem umowy jest ponownie HTML."
            if cleanup_ok else "Szablon usunięto z konfiguracji; usunięcie pliku oczekuje na ponowienie.",
            "success" if cleanup_ok else "warning",
        )
        return redirect(
    _form_editor_url(
        form.id,
        tab="agreement",
        version_id=editable_version.id if editable_version else None,
    )
)


@bp.get("/forms/<int:form_id>/agreement-template/docx/sample")
@bp.get("/forms/<int:form_id>/documents/agreement/example.docx")
@login_required
def agreement_docx_template_sample(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        content = current_app.extensions["services"].agreement_docx_template_service.sample_docx(active_fields_for_form(db, form.id))
        return send_file(BytesIO(content), mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document", as_attachment=True, download_name="przykladowy-szablon-umowy.docx")


@bp.route("/forms/<int:form_id>/documents/agreement/preview", methods=["GET", "POST"])
@login_required
def agreement_template_preview(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        fields = active_fields_for_form(db, form.id)
        request_values = request.form if request.method == "POST" else request.args
        mode = str(request_values.get("preview_mode") or "example").strip().casefold()
        try:
            template_override = None
            if request.method == "POST":
                try:
                    document = _builder_document_from_request()
                except ValueError as exc:
                    raise AgreementPreviewError(str(exc), reason="invalid_template") from exc
                builder_errors = validate_agreement_builder_document(document, fields)
                if builder_errors:
                    errors = [error.as_dict() for error in builder_errors]
                    raise AgreementPreviewError(builder_errors[0].message, reason="invalid_template", errors=errors)
                template_override = render_agreement_builder_template(document)
            template_html, context, _ = _agreement_preview_material(
                form,
                fields,
                mode,
                request.form.get("submission_id") if request.method == "POST" else request.args.get("submission_id"),
                request.form.get("training_id") if request.method == "POST" else request.args.get("training_id"),
                template_override=template_override,
            )
        except AgreementPreviewError as exc:
            return _agreement_preview_error_response(form, mode, exc)
        try:
            rendered_html = render_document_html(current_app._get_current_object(), template_html, context)
            return jsonify({"ok": True, "html": rendered_html})
        except SecurityError:
            return _agreement_preview_error_response(form, mode, _forbidden_template_error())
        except UndefinedError as exc:
            missing = _undefined_variable_name(exc)
            message = _missing_variables_message([missing]) if missing else "Szablon używa zmiennej, dla której nie znaleziono danych."
            error = AgreementPreviewError(message, reason="missing_context_variables", missing_variables=[missing] if missing else [])
            return _agreement_preview_error_response(form, mode, error)
        except Exception:
            current_app.logger.exception("agreement_preview_failed form_id=%s preview_mode=%s", form.id, mode)
            return jsonify({"ok": False, "error": "Nie udało się wygenerować podglądu umowy."}), 500


@bp.route("/forms/<int:form_id>/documents/agreement/example.pdf", methods=["GET", "POST"])
@login_required
def agreement_template_example_pdf(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        fields = active_fields_for_form(db, form.id)
        request_values = request.form if request.method == "POST" else request.args
        mode = str(request_values.get("preview_mode") or "example").strip().casefold()
        try:
            template_override = None
            if request.method == "POST":
                try:
                    document = _builder_document_from_request()
                except ValueError as exc:
                    raise AgreementPreviewError(str(exc), reason="invalid_template") from exc
                builder_errors = validate_agreement_builder_document(document, fields)
                if builder_errors:
                    errors = [error.as_dict() for error in builder_errors]
                    raise AgreementPreviewError(builder_errors[0].message, reason="invalid_template", errors=errors)
                template_override = render_agreement_builder_template(document)
            template_html, context, training = _agreement_preview_material(
                form,
                fields,
                mode,
                request.form.get("submission_id") if request.method == "POST" else request.args.get("submission_id"),
                request.form.get("training_id") if request.method == "POST" else request.args.get("training_id"),
                template_override=template_override,
            )
        except AgreementPreviewError as exc:
            return _agreement_preview_error_response(form, mode, exc)
        try:
            pdf = current_app.extensions["services"].document_service.pdf_render_service.render_document_pdf_bytes(
                app=current_app._get_current_object(),
                template_name="declaration_template.html",
                template_html=template_html,
                context=context,
            )
        except UndefinedError as exc:
            missing = _undefined_variable_name(exc)
            message = _missing_variables_message([missing]) if missing else "Szablon używa zmiennej, dla której nie znaleziono danych."
            error = AgreementPreviewError(message, reason="missing_context_variables", missing_variables=[missing] if missing else [])
            return _agreement_preview_error_response(form, mode, error)
        except Exception:
            current_app.logger.exception("agreement_preview_failed form_id=%s preview_mode=%s", form.id, mode)
            return jsonify({"ok": False, "error": "Nie udało się wygenerować PDF."}), 500
        training_suffix = ""
        if mode == "submission" and training:
            training_suffix = "_" + normalize_slug(str(training.get("id") or training.get("training_id") or training.get("name") or "szkolenie"))
        return send_file(BytesIO(pdf), mimetype="application/pdf", as_attachment=True, download_name=f"przykladowa_umowa_{form.slug}{training_suffix}.pdf")


def _declaration_preview_material(form: Form, fields: list[FormField]) -> tuple[str, dict]:
    definition = form.definition_json or {}
    request_values = request.form if request.method == "POST" else request.args
    mode = str(request_values.get("preview_mode") or "example").strip().casefold()
    if mode not in {"example", "submission"}:
        raise AgreementPreviewError("Nieobsługiwany tryb podglądu.", reason="invalid_preview_mode")
    if request.method == "POST":
        try:
            document = _builder_document_from_request("declaration")
        except ValueError as exc:
            raise AgreementPreviewError(str(exc), reason="invalid_template") from exc
        errors = validate_document_builder_document(
            document,
            fields,
            "declaration",
            form_definition=definition,
        )
        if errors:
            raise AgreementPreviewError(errors[0].message, reason="invalid_template", errors=[error.as_dict() for error in errors])
        template_html = render_document_builder_template(document, "declaration")
    else:
        template_html, template_error = _resolve_declaration_preview_template(definition, fields)
        if template_error:
            raise template_error
    submission = None
    if mode == "submission":
        submission_id = str(request_values.get("submission_id") or "").strip()
        if not submission_id:
            raise AgreementPreviewError("Wybierz zgłoszenie do podglądu deklaracji.", reason="missing_submission")
        submission = current_app.extensions["services"].submission_repository.get_by_id(submission_id)
        if not submission or str(submission.get("form_slug") or "") != form.slug:
            raise AgreementPreviewError("Wybrane zgłoszenie nie należy do tego formularza lub jest niedostępne.", reason="missing_submission")
    context = declaration_preview_context(fields, form_definition=definition, submission=submission)
    context["pdf_image_url"] = current_app.extensions["services"].document_service.resolve_pdf_image_url(definition)
    context["pdf_image_alt"] = definition.get("title", "")
    missing_variables = _missing_agreement_template_variables(template_html, context)
    if missing_variables:
        raise AgreementPreviewError(_missing_variables_message(missing_variables), reason="missing_context_variables", missing_variables=missing_variables)
    return template_html, context


def _resolve_declaration_preview_template(definition: dict, fields: list[FormField] | tuple = ()) -> tuple[str, AgreementPreviewError | None]:
    workflow = definition.get("workflow") or {}
    source = str(workflow.get("declaration_template_source") or "").casefold()
    metadata = workflow.get("declaration_docx_template") or {}
    if not source:
        source = "html" if str(workflow.get("declaration_template_html") or "").strip() else ("docx" if metadata else "builder")
    if source == "builder":
        document = workflow.get("declaration_builder_active_document") or workflow.get("declaration_builder_document") or default_document_builder_document("declaration")
        errors = validate_document_builder_document(
            document,
            fields,
            "declaration",
            form_definition=definition,
        )
        if errors:
            return "", AgreementPreviewError(errors[0].message, reason="invalid_template", errors=[error.as_dict() for error in errors])
        return render_document_builder_template(document, "declaration"), None
    if source == "docx":
        try:
            parsed = current_app.extensions["services"].agreement_docx_template_service.parse_stored_template(metadata)
        except ValueError as exc:
            return "", AgreementPreviewError(str(exc), reason="docx_parse_error")
        unknown = _current_docx_unknown_variables(
            {**metadata, "variables": list(parsed.variables)},
            fields,
            "declaration",
            form_definition=definition,
        )
        if unknown:
            return "", AgreementPreviewError(_missing_variables_message(unknown), reason="missing_context_variables", missing_variables=unknown)
        if str(parsed.html or "").strip():
            return parsed.html, None
        return "", AgreementPreviewError("Nie wgrano szablonu deklaracji Word lub nie udało się go odczytać.", reason="missing_template")
    html_template = str(workflow.get("declaration_template_html") or "").strip()
    if html_template:
        return html_template, None
    return "", AgreementPreviewError("Nie przygotowano szablonu deklaracji.", reason="missing_template")


def _agreement_preview_material(
    form: Form,
    fields: list[FormField],
    preview_mode: str,
    submission_id: str | None,
    training_id: str | None = None,
    *,
    template_override: str | None = None,
) -> tuple[str, dict, dict]:
    definition = form.definition_json or {}
    if preview_mode not in {"example", "submission"}:
        raise AgreementPreviewError("Nieobsługiwany tryb podglądu.", reason="invalid_preview_mode")
    template_html, template_error = (template_override, None) if template_override else _resolve_agreement_preview_template(definition, fields)
    if template_error:
        raise template_error
    submission = None
    selected_training: dict = {}
    if preview_mode == "submission":
        if not submission_id:
            raise AgreementPreviewError("Wybierz zgłoszenie do podglądu umowy.", reason="missing_submission")
        submission = current_app.extensions["services"].submission_repository.get_by_id(submission_id)
        if not submission or str(submission.get("form_slug") or "") != form.slug:
            raise AgreementPreviewError("Wybrane zgłoszenie nie należy do tego formularza lub jest niedostępne.", reason="missing_submission")
        trainings = parse_training_snapshots(submission.get("selected_trainings"))
        if not trainings:
            raise AgreementPreviewError("Wybrane zgłoszenie nie posiada szkolenia, dla którego można wygenerować umowę.", reason="missing_training")
        if training_id:
            selected_training = next(
                (item for item in trainings if str(item.get("id") or item.get("training_id") or "") == str(training_id)),
                {},
            )
            if not selected_training:
                raise AgreementPreviewError("Wybrane szkolenie nie należy do tego zgłoszenia.", reason="missing_training")
        elif len(trainings) > 1:
            raise AgreementPreviewError("Wybierz konkretne szkolenie do podglądu umowy.", reason="missing_training")
        else:
            selected_training = trainings[0]
    context = agreement_preview_context(fields, form_definition=definition, submission=submission, training=selected_training or None)
    context["pdf_image_url"] = current_app.extensions["services"].document_service.resolve_pdf_image_url(definition)
    context["pdf_image_alt"] = definition.get("title", "")
    missing_variables = _missing_agreement_template_variables(template_html, context)
    if missing_variables:
        raise AgreementPreviewError(
            _missing_variables_message(missing_variables),
            reason="missing_context_variables",
            missing_variables=missing_variables,
        )
    return template_html, context, selected_training


def _forbidden_template_error() -> AgreementPreviewError:
    return AgreementPreviewError("Szablon używa niedozwolonej operacji.", reason="invalid_template")


def _missing_agreement_template_variables(template_html: str, context: dict) -> list[str]:
    environment = create_document_environment(current_app._get_current_object())
    try:
        parsed_template = environment.parse(template_html)
    except TemplateSyntaxError as exc:
        raise AgreementPreviewError(
            "Szablon umowy zawiera niepoprawną składnię Jinja.",
            reason="invalid_template",
        ) from exc
    available = set(context) | set(environment.globals)
    return sorted(meta.find_undeclared_variables(parsed_template) - available)


def _missing_variables_message(variable_names: list[str]) -> str:
    formatted = ", ".join("{{ " + name + " }}" for name in variable_names if name)
    if not formatted:
        return "Szablon używa zmiennej, dla której nie znaleziono danych."
    return "Szablon używa zmiennej, dla której nie znaleziono danych: " + formatted + "."


def _undefined_variable_name(exception: UndefinedError) -> str | None:
    match = re.search(r"['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s+is undefined", str(exception))
    return match.group(1) if match else None


def _resolve_agreement_preview_template(definition: dict, fields: list[FormField] | tuple = ()) -> tuple[str, AgreementPreviewError | None]:
    workflow = definition.get("workflow") or {}
    try:
        config = resolve_agreement_document_config(
            workflow,
            context=AGREEMENT_DOCUMENT_CONTEXT_ADMIN_DRAFT,
        )
    except ValueError as exc:
        return "", AgreementPreviewError(str(exc), reason="invalid_template")
    if config.source == "builder":
        document = config.builder_document
        errors = validate_agreement_builder_document(document, fields)
        if errors:
            return "", AgreementPreviewError(
                errors[0].message,
                reason="invalid_template",
                errors=[error.as_dict() for error in errors],
            )
        return render_agreement_builder_template(document), None
    if config.source == "docx":
        metadata = dict(config.template_metadata or {})
        try:
            parsed = current_app.extensions["services"].agreement_docx_template_service.parse_stored_template(metadata)
        except ValueError as exc:
            error = AgreementPreviewError(str(exc), reason="docx_parse_error")
            error.__cause__ = exc
            return "", error
        parsed_metadata = {**metadata, "variables": list(parsed.variables)}
        unknown = _current_docx_unknown_variables(parsed_metadata, fields)
        if unknown:
            return "", AgreementPreviewError(
                _missing_variables_message(unknown),
                reason="missing_context_variables",
                missing_variables=unknown,
            )
        docx_html = str(parsed.html or "").strip()
        if docx_html:
            return docx_html, None
        return "", AgreementPreviewError("Nie wgrano szablonu umowy Word lub nie udało się go odczytać.", reason="missing_template")
    html_template = config.template_html
    if html_template:
        return html_template, None
    return "", AgreementPreviewError("Nie wgrano szablonu umowy Word ani szablonu HTML.", reason="missing_template")


def _current_docx_unknown_variables(
    metadata: dict,
    fields: list[FormField] | tuple,
    document_type: str = "agreement",
    *,
    form_definition: dict | None = None,
) -> list[str]:
    variables = {str(name) for name in metadata.get("variables") or [] if str(name).strip()}
    if not variables:
        return sorted({str(name) for name in metadata.get("unknown_variables") or [] if str(name).strip()})
    available = (
        DeclarationVariableCatalog.context_names(fields, form_definition=form_definition)
        if document_type == "declaration"
        else AgreementVariableCatalog.context_names(fields)
    )
    return sorted(variables - available)


def _document_preview_error_response(form: Form, document_type: str, error: AgreementPreviewError):
    current_app.logger.warning(
        "%s_preview_422 form_id=%s reason=%s missing=%s",
        document_type,
        form.id,
        error.reason,
        error.missing_variables,
    )
    return jsonify(error.as_payload()), 422


def _agreement_preview_error_response(form: Form, preview_mode: str, error: AgreementPreviewError):
    current_app.logger.warning(
        "agreement_preview_422 form_id=%s preview_mode=%s reason=%s missing=%s",
        form.id,
        preview_mode,
        error.reason,
        error.missing_variables,
    )
    if error.reason == "docx_parse_error":
        current_app.logger.exception(
            "agreement_preview_failed form_id=%s preview_mode=%s",
            form.id,
            preview_mode,
        )
    return jsonify(error.as_payload()), 422


def _agreement_docx_editor_context(form: Form, fields: list[FormField]) -> dict:
    definition = form.definition_json or {}
    workflow = definition.get("workflow") or {}
    metadata = dict(workflow.get("contract_docx_template") or {})
    current_unknown = _current_docx_unknown_variables(metadata, fields)
    metadata["unknown_variables"] = current_unknown
    metadata["valid"] = bool(metadata.get("html")) and not current_unknown
    submissions = current_app.extensions["services"].submission_repository.list_by_form(form.slug)
    _, preview_error = _resolve_agreement_preview_template(definition, fields)
    return {
        "agreement_template_variables": agreement_variable_catalog(fields),
        "agreement_docx_metadata": metadata,
        "agreement_preview_available": not preview_error,
        "agreement_preview_error": str(preview_error or ""),
        "agreement_preview_submissions": [
            {
                "submission_id": str(row.get("submission_id") or ""),
                "label": " — ".join(filter(None, [str(row.get("submission_id") or ""), " ".join(filter(None, [str(row.get("imiona") or row.get("first_name") or ""), str(row.get("nazwisko") or row.get("last_name") or "")]))])),
                "trainings": [
                    {
                        "id": str(training.get("id") or training.get("training_id") or ""),
                        "label": str(training.get("name") or training.get("label") or training.get("id") or "Szkolenie"),
                    }
                    for training in parse_training_snapshots(row.get("selected_trainings"))
                ],
            }
            for row in submissions[:100]
            if row.get("submission_id")
        ],
        "agreement_builder_document": normalize_agreement_builder_document(
            workflow.get("contract_builder_document") or default_agreement_builder_document()
        ),
        "agreement_builder_updated_at": workflow.get("contract_builder_updated_at") or "",
        "agreement_builder_is_new": not bool(workflow.get("contract_builder_document")),
        "agreement_builder_can_show_html": g.admin_user.role == ROLE_SUPER_ADMIN,
        "document_builder_known_variables": builder_known_variables(fields, "agreement"),
        "document_builder_activation": builder_activation_state(
            workflow.get("contract_template_source"), workflow.get("contract_builder_active_document"),
            workflow.get("contract_builder_document"), "agreement"),
    }


def _declaration_editor_context(form: Form, fields: list[FormField]) -> dict:
    definition = form.definition_json or {}
    workflow = definition.get("workflow") or {}
    metadata = dict(workflow.get("declaration_docx_template") or {})
    current_unknown = _current_docx_unknown_variables(
        metadata,
        fields,
        "declaration",
        form_definition=definition,
    )
    metadata["unknown_variables"] = current_unknown
    metadata["valid"] = bool(metadata.get("html")) and not current_unknown
    submissions = current_app.extensions["services"].submission_repository.list_by_form(form.slug)
    _, preview_error = _resolve_declaration_preview_template(definition, fields)
    return {
        "declaration_template_variables": declaration_variable_catalog(fields, form_definition=definition),
        "declaration_builder_variables": declaration_builder_variable_catalog(fields, form_definition=definition),
        "declaration_docx_metadata": metadata,
        "declaration_preview_available": not preview_error,
        "declaration_preview_error": str(preview_error or ""),
        "declaration_preview_submissions": [
            {
                "submission_id": str(row.get("submission_id") or ""),
                "label": " — ".join(filter(None, [
                    str(row.get("submission_id") or ""),
                    " ".join(filter(None, [str(row.get("imiona") or row.get("first_name") or ""), str(row.get("nazwisko") or row.get("last_name") or "")]))
                ])),
                "trainings": [],
            }
            for row in submissions[:100]
            if row.get("submission_id")
        ],
        "declaration_builder_document": normalize_document_builder_document(
            workflow.get("declaration_builder_document") or default_document_builder_document("declaration"),
            "declaration",
        ),
        "declaration_builder_updated_at": workflow.get("declaration_builder_updated_at") or "",
        "declaration_builder_is_new": not bool(workflow.get("declaration_builder_document")),
        "declaration_builder_can_show_html": g.admin_user.role == ROLE_SUPER_ADMIN,
    }


def _builder_document_from_request(document_type: str = "agreement") -> dict:
    field_name = "contract_builder_json" if document_type == "agreement" else "declaration_builder_json"
    raw = str(request.form.get("builder_json") or request.form.get(field_name) or "").strip()
    if not raw:
        raise ValueError(f"Brak danych kreatora {'umowy' if document_type == 'agreement' else 'deklaracji'}.")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("Konfiguracja kreatora nie jest poprawnym JSON-em.") from exc
    if not isinstance(value, dict):
        raise ValueError("Konfiguracja kreatora musi być obiektem JSON.")
    return normalize_document_builder_document(value, document_type)


def _builder_is_readonly(db, form: Form) -> bool:
    """Published and archived versions cannot be saved, so the editor must not pretend otherwise."""
    service = current_app.extensions["services"].form_version_service
    with db.no_autoflush:  # the view only normalizes the definition in memory
        return service.has_versions(db, form.id) and service.editable_draft(db, form.id) is None


def _builder_conflict_response(db, form: Form, stamp_key: str, *, document_id: str | None = None):
    """Refuse to overwrite a document that somebody else saved after this editor loaded it.

    The row lock serializes concurrent saves; editors that do not send the stamp keep the old behaviour.
    """
    db.refresh(form, with_for_update=True)
    base = request.form.get("base_updated_at")
    definition = form.definition_json or {}
    holder = _custom_document_entry(definition, document_id) if document_id else definition.get("workflow") or {}
    current = str(holder.get(stamp_key) or "")
    if base is None or base.strip() == current:
        return None
    message = "Dokument został w międzyczasie zapisany przez inną osobę lub w innej karcie. Twoje zmiany nie zostały zapisane."
    return jsonify({"ok": False, "conflict": True, "error": message, "updated_at": current}), 409


def _custom_document_entry(definition: dict, document_id: str) -> dict:
    if document_id in {"declaration", "agreement", "training_agreement"}:
        abort(404)
    document = next((item for item in definition.get("documents") or []
                     if isinstance(item, dict) and item.get("id") == document_id), None)
    if not document:
        abort(404)
    return document


@bp.get("/forms/<int:form_id>/documents/<document_id>/builder")
@login_required
def custom_document_builder_view(form_id: int, document_id: str):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        definition = normalize_admin_form_definition(form.definition_json or {})
        document = _custom_document_entry(definition, document_id)
        fields = active_fields_for_form(db, form.id)
        submissions = current_app.extensions["services"].submission_repository.list_by_form(form.slug)
        return render_template("admin/documents/document_builder.html", form=form,
            document_builder_standalone=True, document_builder_type="document", document_builder_id=document_id,
            document_builder_title=document.get("label") or "Dokument",
            document_builder_description=document.get("description") or "Dodatkowy dokument formularza.",
            document_builder_document=normalize_document_builder_document(
                document.get("builder_document") or default_document_builder_document("document"), "document"),
            document_builder_updated_at=document.get("builder_updated_at") or "",
            document_builder_is_new=not bool(document.get("builder_updated_at")),
            document_builder_variables=declaration_builder_variable_catalog(fields, form_definition=definition),
            document_builder_submissions=[{"submission_id": row["submission_id"], "label": row["submission_id"], "trainings": []}
                for row in submissions[:100] if row.get("submission_id")],
            document_builder_can_show_html=g.admin_user.role == ROLE_SUPER_ADMIN,
            document_docx_metadata=document.get("template_metadata") or {},
            document_builder_known_variables=builder_known_variables(fields, "document", form_definition=definition),
            document_builder_activation=builder_activation_state(
                document.get("template_source"), document.get("builder_active_document"),
                document.get("builder_document"), "document"),
            document_builder_readonly=_builder_is_readonly(db, form),
            document_builder_docx_url=url_for("admin.custom_document_docx_upload", form_id=form_id, document_id=document_id),
            document_builder_save_url=url_for("admin.custom_document_builder_save", form_id=form_id, document_id=document_id),
            document_builder_preview_url=url_for("admin.custom_document_builder_preview", form_id=form_id, document_id=document_id),
            document_builder_pdf_url=url_for("admin.custom_document_builder_pdf", form_id=form_id, document_id=document_id),
            document_builder_import_url="")


@bp.post("/forms/<int:form_id>/documents/<document_id>/docx")
@login_required
def custom_document_docx_upload(form_id: int, document_id: str):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        editable_version = _editable_form_version(db, form, materialize=True)
        definition = deepcopy(form.definition_json or {})
        entry = _custom_document_entry(definition, document_id)
        uploaded = request.files.get("custom_docx_template")
        if not uploaded or not uploaded.filename:
            flash("Wybierz szablon DOCX.", "error")
            return redirect(url_for("admin.custom_document_builder_view", form_id=form_id, document_id=document_id))
        try:
            metadata = current_app.extensions["services"].agreement_docx_template_service.upload(
                form_slug=form.slug, filename=uploaded.filename, content=uploaded.read(),
                fields=active_fields_for_form(db, form.id), uploaded_by_user_id=g.admin_user.id,
                document_type="document", document_id=document_id, form_definition=definition,
                version_key=f"{editable_version.version_major}-{editable_version.version_minor}-{editable_version.id}"
                    if editable_version else None)
        except (DocxTemplateParseError, ValueError) as exc:
            flash(str(exc), "error")
            return redirect(url_for("admin.custom_document_builder_view", form_id=form_id, document_id=document_id))
        entry["template_metadata"] = {key: value for key, value in metadata.items() if key != "builder_document"}
        if metadata.get("builder_document"):
            imported = normalize_document_builder_document(metadata["builder_document"], "document")
            if not validate_document_builder_document(imported, active_fields_for_form(db, form.id),
                    "document", form_definition=definition):
                entry["builder_document"] = imported
        entry["template_source"] = "docx"
        form.definition_json = definition
        _sync_editable_form_version(db, form)
        db.commit()
        flash("Szablon DOCX zapisano dla dokumentu.", "success")
        return redirect(url_for("admin.custom_document_builder_view", form_id=form_id, document_id=document_id))


@bp.post("/forms/<int:form_id>/documents/<document_id>/builder")
@login_required
def custom_document_builder_save(form_id: int, document_id: str):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        _editable_form_version(db, form)
        conflict = _builder_conflict_response(db, form, "builder_updated_at", document_id=document_id)
        if conflict:
            return conflict
        definition = deepcopy(form.definition_json or {})
        entry = _custom_document_entry(definition, document_id)
        fields = active_fields_for_form(db, form.id)
        try:
            builder = _builder_document_from_request("document")
            errors = validate_document_builder_document(builder, fields, "document", form_definition=definition)
        except ValueError as exc:
            return jsonify({"ok": False, "errors": [{"path": "blocks", "message": str(exc)}]}), 422
        if errors:
            return jsonify({"ok": False, "errors": [error.as_dict() for error in errors]}), 422
        action = str(request.form.get("action") or "draft")
        if action not in {"draft", "activate"}:
            return jsonify({"ok": False, "error": "Nieprawidłowa czynność."}), 422
        now = datetime.now().astimezone().isoformat()
        entry["builder_document"] = builder
        entry["builder_updated_at"] = now
        entry["builder_updated_by"] = g.admin_user.id
        entry["builder_status"] = "active" if action == "activate" else "draft"
        if action == "activate":
            entry["builder_active_document"] = builder
            entry["template_source"] = "builder"
        form.definition_json = definition
        _sync_editable_form_version(db, form)
        db.commit()
        return jsonify({
            "ok": True, "status": entry["builder_status"], "updated_at": now,
            "activation": builder_activation_state(
                entry.get("template_source"), entry.get("builder_active_document"), builder, "document"),
        })


def _custom_document_preview_material(form, document_id, fields):
    definition = form.definition_json or {}
    _custom_document_entry(definition, document_id)
    builder = _builder_document_from_request("document")
    errors = validate_document_builder_document(builder, fields, "document", form_definition=definition)
    if errors:
        raise ValueError(errors[0].message)
    submission = None
    submission_id = str(request.form.get("submission_id") or "").strip()
    if submission_id:
        submission = current_app.extensions["services"].submission_repository.get_by_id(submission_id)
        if not submission or submission.get("form_slug") != form.slug:
            raise ValueError("Wybrane zgłoszenie nie należy do formularza.")
    context = declaration_preview_context(fields, form_definition=definition, submission=submission)
    context["pdf_image_url"] = current_app.extensions["services"].document_service.resolve_pdf_image_url(definition)
    return render_document_builder_template(builder, "document"), context


@bp.post("/forms/<int:form_id>/documents/<document_id>/preview")
@login_required
def custom_document_builder_preview(form_id: int, document_id: str):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        try:
            template_html, context = _custom_document_preview_material(form, document_id, active_fields_for_form(db, form.id))
            return jsonify({"ok": True, "html": render_document_html(current_app._get_current_object(), template_html, context)})
        except SecurityError:
            return jsonify({"ok": False, "errors": [{"path": "blocks", "message": str(_forbidden_template_error())}]}), 422
        except (ValueError, UndefinedError) as exc:
            return jsonify({"ok": False, "errors": [{"path": "blocks", "message": str(exc)}]}), 422


@bp.post("/forms/<int:form_id>/documents/<document_id>/example.pdf")
@login_required
def custom_document_builder_pdf(form_id: int, document_id: str):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        try:
            template_html, context = _custom_document_preview_material(form, document_id, active_fields_for_form(db, form.id))
            pdf = current_app.extensions["services"].document_service.pdf_render_service.render_document_pdf_bytes(
                app=current_app._get_current_object(), template_name="declaration_template.html",
                template_html=template_html, context=context)
        except (ValueError, UndefinedError) as exc:
            return jsonify({"ok": False, "errors": [{"path": "blocks", "message": str(exc)}]}), 422
        return send_file(BytesIO(pdf), mimetype="application/pdf", as_attachment=True,
                         download_name=f"przykladowy_{document_id}.pdf")


def _audit_training_catalog_actions(
    form_slug: str,
    actions: list[dict],
) -> None:
    audit_service = current_app.extensions["services"].audit_log_service
    for action in actions:
        try:
            audit_service.log_event(
                f"TRAINING_{str(action.get('action') or '').upper()}",
                f"form:{form_slug}",
                form_slug,
                old_value=action.get("old_value"),
                new_value=action.get("new_value"),
                actor=str(getattr(g.admin_user, "email", "") or "admin"),
                metadata={
                    "training_id": action.get("training_id"),
                    "training_name": action.get("training_name"),
                    "reason": action.get("reason"),
                    "was_used": bool(action.get("was_used")),
                    "actor_id": action.get("actor_id"),
                    "action_created_at": action.get("created_at"),
                },
            )
        except Exception:
            current_app.logger.exception(
                "training_catalog_audit_failed form_slug=%s training_id=%s",
                form_slug,
                action.get("training_id"),
            )


def _used_training_ids_for_form(db, form_slug: str) -> set[str]:
    """Include normalized rows and legacy selection/agreement JSON."""
    used = {
        str(training_id).strip()
        for training_id in db.execute(
            select(SubmissionTraining.training_id)
            .join(
                FormSubmission,
                FormSubmission.id == SubmissionTraining.submission_id,
            )
            .where(FormSubmission.form_slug == form_slug)
            .distinct()
        ).scalars()
        if str(training_id).strip()
    }
    legacy_rows = db.execute(
        select(
            FormSubmission.selected_trainings,
            FormSubmission.training_agreements,
        ).where(FormSubmission.form_slug == form_slug)
    ).all()
    for selected_trainings, raw_agreements in legacy_rows:
        used.update(
            str(training.get("id") or "").strip()
            for training in parse_training_snapshots(selected_trainings)
            if str(training.get("id") or "").strip()
        )
        try:
            agreements = json.loads(str(raw_agreements or "[]"))
        except (TypeError, json.JSONDecodeError):
            agreements = []
        for agreement in agreements if isinstance(agreements, list) else []:
            if not isinstance(agreement, dict):
                continue
            nested_training = (
                agreement.get("training")
                if isinstance(agreement.get("training"), dict)
                else {}
            )
            training_id = str(
                agreement.get("training_id")
                or nested_training.get("id")
                or agreement.get("id")
                or ""
            ).strip()
            if training_id:
                used.add(training_id)
    return used


def _normalize_form_editor_tab(value: str | None, role: str) -> str:
    tab = str(value or "basic").strip().lower()
    if tab not in FORM_EDITOR_TABS:
        return "basic"
    if tab in {"permissions", "advanced"} and role != ROLE_SUPER_ADMIN:
        return "basic"
    return tab


def _tab_for_form_error(errors: list[str], fallback: str, form_data) -> str:
    text = " ".join(errors).lower()
    if "szerokość logo" in text:
        return "appearance"
    if (
        form_data.get("workflow_use_advanced_json") == "on"
        or form_data.get("use_form_definition_json") == "on"
    ) and ("json" in text or "konfigurac" in text):
        return "advanced"
    if "deklarac" in text:
        return "declaration"
    if "umow" in text or "contract" in text or "agreement" in text:
        return "agreement"
    if "szkol" in text or "training" in text:
        return "trainings"
    if fallback == "workflow" and ("etap" in text or "workflow.steps" in text):
        return "workflow"
    if "workflow" in text or "etap" in text or "status" in text or "decyzj" in text:
        return "workflow"
    if "mail" in text or "e-mail" in text or "smtp" in text:
        return "emails"
    if "regulamin" in text or "plik" in text:
        return "documents"
    if "slug" in text or "nazwa" in text or "tytu" in text:
        return "basic"
    return fallback


def _instruction_config_from_admin_form(
    form_data,
    *,
    existing: dict | None = None,
    workflow: dict | None = None,
    allow_advanced_json: bool = False,
) -> dict:
    workflow_builder_json = (
        form_data.get("workflow_json")
        if allow_advanced_json and form_data.get("workflow_use_advanced_json") == "on"
        else form_data.get("workflow_builder_json")
    )
    if workflow_builder_json:
        parsed_workflow = json.loads(workflow_builder_json)
        if not isinstance(parsed_workflow, dict):
            raise ValueError("Niepoprawna konfiguracja etapów workflow.")
        normalized_workflow = WorkflowConfigNormalizer().normalize(parsed_workflow)
        stages = [
            {
                "key": step["id"],
                "label": step["user_label"],
                "status_codes": [step["status"]],
                "description": step["description"],
                "next_action": step["next_action"],
                "final": step["final"],
                "rejected": step["rejected"],
                "show_only_when_current": step["show_only_when_current"],
                "sort_order": index,
            }
            for index, step in enumerate(normalized_workflow["steps"], start=1)
        ]
        return reconcile_instruction_config(
            existing,
            normalized_workflow,
            active_stages=stages,
            title=form_data.get("instruction_title", ""),
            description=form_data.get("user_instruction", ""),
        )
    raw_json = form_data.get("user_instruction_config")
    if raw_json is None:
        stages = (existing or {}).get("stages", [])
    else:
        parsed = json.loads(raw_json or "{}")
        if not isinstance(parsed, dict):
            raise ValueError("Niepoprawna konfiguracja instrukcji.")
        stages = parsed.get("stages", [])
    normalized = normalize_instruction_config(
        {"title": form_data.get("instruction_title", ""), "description": form_data.get("user_instruction", ""), "stages": stages}
    )
    return reconcile_instruction_config(normalized, workflow or {})


def _workflow_editor_context(
    workflow: dict,
    *,
    workflow_json: str | None = None,
    instruction_config: dict | None = None,
    draft_definition: dict | None = None,
) -> dict:
    normalizer = WorkflowConfigNormalizer()
    normalized = normalizer.normalize(workflow)
    instruction_view = reconcile_instruction_config(instruction_config, normalized)
    instructions_by_key = {
        str(stage.get("key") or ""): stage
        for stage in instruction_view.get("stages", [])
        if stage.get("active", True)
    }
    instructions_by_status = {
        str(status): stage
        for stage in instruction_view.get("stages", [])
        if stage.get("active", True)
        for status in stage.get("status_codes", [])
    }
    for step in normalized.get("steps", []):
        instruction = instructions_by_key.get(str(step.get("id") or "")) or instructions_by_status.get(
            str(step.get("status") or "")
        )
        if instruction:
            step["description"] = instruction.get("description") or ""
            step["next_action"] = instruction.get("next_action") or ""
            step["show_only_when_current"] = instruction.get("show_only_when_current", False)
    converted = False
    editor_fields = (draft_definition or {}).get("fields")
    if draft_definition is not None:
        from services.workflow_config_service import collapse_draft_document_stages
        prepared_definition = collapse_draft_document_stages({**draft_definition, "workflow": normalized})
        prepared = prepared_definition["workflow"]
        editor_fields = prepared_definition.get("fields", [])
        converted = prepared["steps"] != normalized["steps"]
        if converted:
            normalized = prepared
            normalized["document_stage_conversion"] = True
    instruction_view = reconcile_instruction_config(instruction_view, normalized)
    existing_statuses = [step.get("status") for step in normalized.get("steps", [])]
    with db_session_factory()() as catalog_db:
        decision_catalog = [
            {"definition_id": item.id, "code": item.code, "label": item.label, "semantic_category": item.semantic_category,
             "description": item.description, "sort_order": item.sort_order}
            for item in current_app.extensions["services"].decision_definition_service.list_catalog(catalog_db, include_inactive=False)
        ]
    for decision in normalized.get("decision_settings", []):
        existing_statuses.extend((decision.get("yes_status"), decision.get("no_status")))
    from services.workflow_config_service import is_participant_stage
    return {
        "workflow_builder": normalized,
        "participant_workflow_steps": [step for step in normalized.get("steps") or []
            if is_participant_stage(step, normalized)],
        "workflow_documents_converted": converted,
        "workflow_converted_fields": editor_fields,
        "workflow_decision_catalog": decision_catalog,
        "workflow_json": workflow_json if workflow_json is not None else format_json(normalized),
        "workflow_statuses": workflow_status_options(existing_statuses),
        "workflow_advanced_elements": normalizer.advanced_elements(normalized),
        "instruction_config_view": instruction_view,
    }


@bp.post("/forms/<int:form_id>/workflow/repair-agreement-confirmation")
@login_required
def form_repair_agreement_confirmation(form_id: int):
    """Persist the focused repair exposed by the workflow editor."""
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        _editable_form_version(db, form)
        definition = dict(form.definition_json or {})
        workflow, changed = repair_agreement_confirmation_path(definition.get("workflow") or {})
        if not changed:
            flash("Ścieżka podpisu urzędu jest już poprawna albo potwierdzenie podpisu nie jest wymagane.", "info")
            return redirect(
    _form_editor_url(
        form.id,
        tab="workflow",
        version_id=None,
    )
)
        definition["workflow"] = WorkflowConfigNormalizer().normalize(workflow)
        form.definition_json = definition
        form.user_instruction_config = reconcile_instruction_config(
            form.user_instruction_config,
            definition["workflow"],
        )
        _sync_editable_form_version(db, form)
        db.commit()
    flash("Naprawiono ścieżkę podpisu urzędu. Dodano lub uaktywniono wymagany etap.", "success")
    return redirect(
    _form_editor_url(
        form.id,
        tab="workflow",
        version_id=None,
    )
)


@bp.post("/forms/<int:form_id>/share-link/regenerate")
@login_required
def form_share_link_regenerate(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(
            db,
            form_id,
            manage=True,
        )

        if not (
            form.is_active
            and form.is_public
            and not form.is_listed
        ):
            return jsonify(
                {
                    "ok": False,
                    "error": (
                        "Link prywatny można wygenerować tylko "
                        "dla formularza w trybie „Tylko przez link”."
                    ),
                }
            ), 400

        token, token_hash = generate_share_token()
        encrypted_token = encrypt_share_token(token)

        form.share_token_hash = token_hash
        form.share_token_encrypted = encrypted_token

        db.commit()

        share_url = url_for(
            "public_forms.form_page",
            slug=form.slug,
            access=token,
            _external=True,
        )

    return jsonify(
        {
            "ok": True,
            "url": share_url,
        }
    )

@bp.get("/forms/<int:form_id>/share-link/current")
@login_required
def form_share_link_current(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)

        if not (form.is_active and form.is_public and not form.is_listed):
            return jsonify(ok=False, error="Link niedostępny."), 400

        if not form.share_token_encrypted:
            return jsonify(
                ok=False,
                needs_import=bool(form.share_token_hash),
                error="Brak zapisanego aktualnego linku.",
            ), 409

        try:
            token = decrypt_share_token(form.share_token_encrypted)
        except (RuntimeError, ValueError):
            return jsonify(
                ok=False,
                error="Nie można odczytać zaszyfrowanego linku.",
            ), 503

        if not verify_share_token(form.share_token_hash, token):
            return jsonify(ok=False, error="Niezgodny token dostępu."), 409

        url = url_for(
            "public_forms.form_page",
            slug=form.slug,
            access=token,
            _external=True,
        )

    response = jsonify(ok=True, url=url)
    response.headers["Cache-Control"] = "private, no-store"
    return response

@bp.post("/forms/<int:form_id>/share-link/restore")
@login_required
def form_share_link_restore(form_id: int):
    from urllib.parse import parse_qs, urlsplit

    existing_link = (request.form.get("existing_link") or "").strip()
    parsed = urlsplit(existing_link)
    tokens = parse_qs(parsed.query).get("access", [])

    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)

        if not (form.is_active and form.is_public and not form.is_listed):
            return jsonify(ok=False, error="Link niedostępny."), 400

        expected_path = url_for(
            "public_forms.form_page",
            slug=form.slug,
        )

        if (
            parsed.scheme not in ("http", "https")
            or parsed.path != expected_path
            or len(tokens) != 1
            or not verify_share_token(form.share_token_hash, tokens[0])
        ):
            return jsonify(
                ok=False,
                error="Podany link nie odpowiada aktualnemu tokenowi formularza.",
            ), 400

        form.share_token_encrypted = encrypt_share_token(tokens[0])
        db.commit()

    return jsonify(ok=True)

@bp.post("/forms/<int:form_id>/toggle")
@login_required
def form_toggle(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        form.is_active = not form.is_active
        db.commit()
        is_active = form.is_active
    flash("Formularz został aktywowany." if is_active else "Formularz został dezaktywowany.", "success")
    return redirect(url_for("admin.forms_list"))


@bp.post("/forms/<int:form_id>/public/toggle")
@login_required
def form_public_toggle(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        form.is_public = not form.is_public
        db.commit()
        is_public = form.is_public
    flash("Formularz jest widoczny publicznie." if is_public else "Formularz został ukryty publicznie.", "success")
    return redirect(url_for("admin.forms_list"))


@bp.post("/forms/<int:form_id>/training-selection/toggle")
@login_required
def form_training_selection_toggle(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        form.training_selection_open = not form.training_selection_open
        db.commit()
        is_open = form.training_selection_open
    flash(
        "Nabór na szkolenia został otwarty."
        if is_open
        else "Nabór na szkolenia został zamknięty. Istniejące wybory pozostają bez zmian.",
        "success",
    )
    return redirect(
    _form_editor_url(
        form_id,
        tab="trainings",
    )
)
    


BUILDER_REQUEST_HEADER = "X-Form-Builder"
BUILDER_READONLY_MESSAGE = (
    "Ta wersja formularza nie jest już wersją roboczą (została opublikowana lub zarchiwizowana). "
    "Edytor działa w trybie tylko do odczytu."
)


class _BuilderReadOnly(Exception):
    pass


def _builder_json_request() -> bool:
    return request.headers.get(BUILDER_REQUEST_HEADER) == "1"


def _builder_revision_for(form: Form, version: FormVersion | None) -> str:
    return builder_revision(version.definition_json if version is not None else form.definition_json)


def _builder_editable_version(db, form: Form) -> FormVersion | None:
    try:
        return _editable_form_version(db, form, materialize=True)
    except HTTPException as exc:
        if exc.code == 409:
            raise _BuilderReadOnly(BUILDER_READONLY_MESSAGE) from exc
        raise
    except FormVersionError as exc:
        raise _BuilderReadOnly(str(exc) or BUILDER_READONLY_MESSAGE) from exc


def _builder_candidate(db, form: Form) -> tuple[dict, list[FormField], FormVersion | None, list]:
    """Stosuje stan edytora w bieżącej transakcji. Wywołujący MUSI wykonać rollback."""
    editable_version = _builder_editable_version(db, form)
    availability_definition, _workflow_steps = _field_workflow_context(form)
    state = json.loads(request.form.get("builder_state", "[]"))
    apply_builder_state(
        db,
        form,
        state,
        field_types=set(FIELD_TYPES),
        availability_definition=availability_definition,
    )
    fields = active_fields_for_form(db, form.id)
    if editable_version is not None:
        definition = current_app.extensions["services"].form_version_service.build_snapshot(form, fields)
    else:
        definition = deepcopy(form.definition_json or {})
    return definition, fields, editable_version, state if isinstance(state, list) else []


def _builder_json_save(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        try:
            editable_version = _builder_editable_version(db, form)
        except _BuilderReadOnly as exc:
            db.rollback()
            return jsonify(status="readonly", message=str(exc)), 409
        current_revision = _builder_revision_for(form, editable_version)
        base_revision = str(request.form.get("base_revision") or "").strip()
        if base_revision and base_revision != current_revision:
            db.rollback()
            return jsonify(
                status="conflict",
                message=(
                    "Pola formularza zostały w międzyczasie zmienione przez inną osobę lub w innej karcie. "
                    "Twoje zmiany nie zostały zapisane."
                ),
                revision=current_revision,
            ), 409
        availability_definition, _workflow_steps = _field_workflow_context(form)
        try:
            builder_state = json.loads(request.form.get("builder_state", "[]"))
            apply_builder_state(
                db,
                form,
                builder_state,
                field_types=set(FIELD_TYPES),
                availability_definition=availability_definition,
            )
        except (json.JSONDecodeError, FormBuilderError) as exc:
            db.rollback()
            return jsonify(status="invalid", errors=[str(exc) or "Nie udało się odczytać danych edytora."]), 422
        version = _sync_editable_form_version(db, form)
        db.commit()
        fields = active_fields_for_form(db, form.id)
        return jsonify(
            status="saved",
            revision=_builder_revision_for(form, version),
            saved_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            fields=serialize_builder_fields(form, fields),
        )


@bp.post("/forms/<int:form_id>/fields/validate")
@login_required
def form_fields_validate(form_id: int):
    """Walidacja stanu edytora wspólnym walidatorem publikacji, bez zapisu."""
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        state: list = []
        try:
            definition, _fields, _version, state = _builder_candidate(db, form)
            messages = validate_admin_form_config(definition, mail_sending_enabled=form.mail_mode != "disabled")
            if not any(
                isinstance(field, dict) and field.get("name")
                for field in definition.get("fields") or []
            ):
                messages.append("Wersja nie zawiera pól formularza.")
            blocking_save = []
        except _BuilderReadOnly as exc:
            return jsonify(status="readonly", message=str(exc)), 409
        except json.JSONDecodeError:
            return jsonify(status="invalid", errors=["Nie udało się odczytać danych edytora."]), 422
        except FormBuilderError as exc:
            messages = []
            blocking_save = [str(exc)]
        finally:
            db.rollback()
    try:
        submitted_fields = json.loads(request.form.get("builder_state", "[]"))
    except json.JSONDecodeError:
        submitted_fields = []
    submitted_fields = submitted_fields if isinstance(submitted_fields, list) else []
    return jsonify(
        status="ok",
        save_errors=field_references_for_messages(blocking_save, submitted_fields),
        publish_errors=field_references_for_messages(messages, submitted_fields),
    )


@bp.post("/forms/<int:form_id>/fields/preview")
@login_required
def form_fields_preview(form_id: int):
    """Podgląd stanu edytora publicznym szablonem formularza, bez zapisu i bez wysyłki."""
    from routes.public_forms import version_to_public_form, form_to_definition, form_to_public_meta
    from form_loader import form_definition_for_stage

    def render_preview(db, form, version, fields) -> str:
        if version is not None:
            form_meta, public_definition = version_to_public_form(db, form, version)
        else:
            public_definition = form_to_definition(form, fields)
            form_meta = form_to_public_meta(form)
        return render_template(
            "form_page.html",
            slug=form.slug,
            form_meta=form_meta,
            form_definition=form_definition_for_stage(public_definition, FIELD_STAGE_INITIAL),
            errors={},
            values={},
            draft_enabled=False,
            form_action="about:blank",
            builder_preview_mode=True,
        )

    fallback_reason = ""
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        try:
            definition, fields, version, _state = _builder_candidate(db, form)
            if version is not None:
                version.definition_json = definition
            html = render_preview(db, form, version, fields)
        except _BuilderReadOnly as exc:
            db.rollback()
            return jsonify(status="readonly", message=str(exc)), 409
        except json.JSONDecodeError:
            db.rollback()
            return jsonify(status="invalid", errors=["Nie udało się odczytać danych edytora."]), 422
        except FormBuilderError as exc:
            # Bieżących zmian nie da się zastosować – pokazujemy ostatnio zapisaną wersję roboczą z wyraźnym komunikatem.
            db.rollback()
            fallback_reason = str(exc) or "Nieprawidłowa konfiguracja pól."
            form = ensure_form_access(db, form_id, manage=True)
            version = _builder_editable_version(db, form)
            html = render_preview(db, form, version, active_fields_for_form(db, form.id))
        finally:
            db.rollback()
    response = current_app.response_class(html, mimetype="text/html")
    response.headers["Cache-Control"] = "no-store, private"
    if fallback_reason:
        response.headers["X-Builder-Preview-Fallback"] = url_quote(fallback_reason)
    return response


@bp.route("/forms/<int:form_id>/fields", methods=["GET", "POST"])
@login_required
def form_fields(form_id: int):
    if request.method == "POST" and request.form.get("action") == "builder_save" and _builder_json_request():
        return _builder_json_save(form_id)
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        editable_version = _editable_form_version(db, form, materialize=True)
        editor_version_id = editable_version.id if editable_version else None
        fields_url = lambda: url_for(
            "admin.form_fields", form_id=form.id, form_version_id=editor_version_id
        )
        form.editable_version_id = editable_version.id if editable_version else None
        form.editable_version_label = editable_version.version_label if editable_version else ""
        fields = active_fields_for_form(db, form.id)
        availability_definition, workflow_steps = _field_workflow_context(form)
        if request.method == "POST":
            action = request.form.get("action", "save")
            if action == "builder_save":
                base_revision = str(request.form.get("base_revision") or "").strip()
                if base_revision and base_revision != _builder_revision_for(form, editable_version):
                    db.rollback()
                    flash(
                        "Pola formularza zostały w międzyczasie zmienione przez inną osobę. "
                        "Zmiany nie zostały zapisane — otwórz edytor ponownie.",
                        "error",
                    )
                    return redirect(fields_url())
                try:
                    builder_state = json.loads(request.form.get("builder_state", "[]"))
                    apply_builder_state(
                        db,
                        form,
                        builder_state,
                        field_types=set(FIELD_TYPES),
                        availability_definition=availability_definition,
                    )
                except (json.JSONDecodeError, FormBuilderError) as exc:
                    db.rollback()
                    flash(str(exc) or "Nie udało się odczytać danych edytora.", "error")
                    return redirect(fields_url())
                _sync_editable_form_version(db, form)
                db.commit()
                flash("Układ i pola formularza zostały zapisane.", "success")
                return redirect(fields_url())
            if action == "add":
                field_name = normalize_slug(request.form.get("new_name", "")).replace("-", "_")
                if not field_name:
                    flash("Podaj nazwę pola.", "error")
                    return redirect(fields_url())
                try:
                    new_availability = _availability_from_form(
                        request.form, "new_", availability_definition, workflow_steps
                    )
                except ValueError as exc:
                    flash(str(exc), "error")
                    return redirect(fields_url())
                existing = db.execute(
                    select(FormField).where(FormField.form_id == form.id, FormField.name == field_name)
                ).scalar_one_or_none()
                if existing:
                    existing.active = True
                    existing.label = request.form.get("new_label", "").strip() or existing.label or field_name
                    existing.type = request.form.get("new_type", "text") if request.form.get("new_type") in FIELD_TYPES else "text"
                    existing.section = request.form.get("new_section", "").strip()
                    _set_field_availability(existing, new_availability, availability_definition)
                    existing.sort_order = parse_int(request.form.get("new_sort_order"), len(fields) + 1)
                    existing.options = parse_field_options(existing.type, request.form.get("new_options", ""))
                    saved_field = existing
                else:
                    saved_field = FormField(
                            form_id=form.id,
                            name=field_name,
                            label=request.form.get("new_label", "").strip() or field_name,
                            type=request.form.get("new_type", "text") if request.form.get("new_type") in FIELD_TYPES else "text",
                            required=False,
                            section=request.form.get("new_section", "").strip(),
                            stage=FieldAvailabilityService().initial_step(availability_definition),
                            availability_json=new_availability,
                            sort_order=parse_int(request.form.get("new_sort_order"), len(fields) + 1),
                            options=parse_field_options(request.form.get("new_type", "text"), request.form.get("new_options", "")),
                            active=True,
                        )
                    db.add(saved_field)
                _set_field_availability(saved_field, new_availability, availability_definition)
                _update_document_field_labels(
                    form,
                    {field_name: request.form.get("new_document_label", "").strip()},
                )
                _update_file_field_config(form, field_name, request.form, "new_", saved_field.type)
                _sync_editable_form_version(db, form)
                db.commit()
                flash("Pole formularza zostało dodane.", "success")
                return redirect(fields_url())
            if action.startswith("delete:"):
                field_id = parse_optional_int(action.split(":", 1)[1])
                field = db.get(FormField, field_id) if field_id else None
                if not field or field.form_id != form.id:
                    abort(404)
                field.active = False
                _sync_editable_form_version(db, form)
                db.commit()
                flash("Pole zostało ukryte. Dane historyczne pozostają w zgłoszeniach.", "success")
                return redirect(fields_url())

            for field in fields:
                prefix = f"field_{field.id}_"
                field.label = request.form.get(prefix + "label", "").strip() or field.name
                field.type = request.form.get(prefix + "type", "").strip() if request.form.get(prefix + "type") in FIELD_TYPES else field.type
                field.section = request.form.get(prefix + "section", "").strip()
                try:
                    availability = _availability_from_form(
                        request.form, prefix, availability_definition, workflow_steps, fallback_field=field
                    )
                except ValueError as exc:
                    flash(f"{field.label or field.name}: {exc}", "error")
                    return redirect(fields_url())
                _set_field_availability(field, availability, availability_definition)
                field.sort_order = parse_int(request.form.get(prefix + "sort_order"), field.sort_order)
                field.options = parse_field_options(field.type, request.form.get(prefix + "options", ""))
            _update_document_field_labels(
                form,
                {
                    field.name: request.form.get(f"field_{field.id}_document_label", "").strip()
                    for field in fields
                },
            )
            for field in fields:
                _update_file_field_config(form, field.name, request.form, f"field_{field.id}_", field.type)
            _sync_editable_form_version(db, form)
            db.commit()
            flash("Pola formularza zostały zapisane.", "success")
            return redirect(fields_url())
        definition_fields_by_name = {
            str(item.get("name")): item
            for item in (form.definition_json or {}).get("fields", [])
            if isinstance(item, dict) and item.get("name")
        }
        availability_service = FieldAvailabilityService()
        field_availability = {
            field.name: availability_service.normalize_field(
                {
                    "name": field.name,
                    "stage": field.stage,
                    "required": field.required,
                    "availability": field.availability_json
                    or definition_fields_by_name.get(field.name, {}).get("availability")
                    or [],
                },
                availability_definition,
            )["availability"]
            for field in fields
        }
        builder_fields = serialize_builder_fields(form, fields)
        builder_editor = {
            "revision": _builder_revision_for(form, editable_version),
            "versioned": editable_version is not None,
            "version_id": editor_version_id,
            "version_label": editable_version.version_label if editable_version else "",
            "version_status": editable_version.status if editable_version else "",
            "autosave": editable_version is not None,
            "save_url": fields_url(),
            "validate_url": url_for("admin.form_fields_validate", form_id=form.id, form_version_id=editor_version_id),
            "preview_url": url_for("admin.form_fields_preview", form_id=form.id, form_version_id=editor_version_id),
            "versions_url": url_for("admin.form_versions", form_id=form.id),
            "forms_url": url_for("admin.forms_list"),
        }
        return render_template(
            "admin/forms/fields.html",
            form=form,
            editable_version=editable_version,
            fields=fields,
            builder_fields=builder_fields,
            builder_editor=builder_editor,
            layout_widths=LAYOUT_WIDTHS,
            field_types=FIELD_TYPES,
            field_stages=FIELD_STAGES,
            workflow_steps=workflow_steps,
            field_availability=field_availability,
            initial_workflow_step=FieldAvailabilityService().initial_step(availability_definition),
            field_options_text=field_options_text,
            document_field_labels=(form.definition_json or {}).get("document_field_labels") or {},
            field_configs={
                str(item.get("name")): item
                for item in (form.definition_json or {}).get("fields", [])
                if isinstance(item, dict) and item.get("name")
            },
        )


def _update_file_field_config(form: Form, field_name: str, form_data, prefix: str, field_type: str) -> None:
    if field_type != "file":
        return
    definition = deepcopy(form.definition_json or {})
    fields = list(definition.get("fields") or [])
    config = next((item for item in fields if isinstance(item, dict) and item.get("name") == field_name), None)
    if config is None:
        config = {"name": field_name, "type": "file"}
        fields.append(config)
    split_values = lambda key, default="": [
        item.strip().lower().lstrip(".") for item in str(form_data.get(prefix + key, default) or "").replace("\n", ",").split(",") if item.strip()
    ]
    condition_field = str(form_data.get(prefix + "required_if_field", "") or "").strip()
    condition_operator = str(form_data.get(prefix + "required_if_operator", "equals") or "equals").strip()
    condition_value = str(form_data.get(prefix + "required_if_value", "") or "").strip()
    condition = None
    if condition_field:
        from validators.form_config_validator import FIELD_CONDITION_LIST_OPERATORS, FIELD_CONDITION_OPERATORS
        if condition_operator not in FIELD_CONDITION_OPERATORS:
            abort(400, description="Nieznany operator warunku pola.")
        parsed_value = ([item.strip() for item in condition_value.split(",") if item.strip()]
                        if condition_operator in FIELD_CONDITION_LIST_OPERATORS else
                        None if condition_operator in {"is_empty", "is_not_empty"} else condition_value)
        condition = {"field": condition_field, "operator": condition_operator, "value": parsed_value}
    from services.upload_validation import SAFE_ATTACHMENT_EXTENSIONS, SAFE_ATTACHMENT_MIME_TYPES
    extensions = split_values("allowed_extensions", "pdf") or ["pdf"]
    mime_types = split_values("allowed_mime_types")
    max_size_mb = parse_int(form_data.get(prefix + "max_size_mb"), 10)
    max_files = parse_int(form_data.get(prefix + "max_files"), 1)
    if not set(extensions).issubset(SAFE_ATTACHMENT_EXTENSIONS):
        abort(400, description="Niedozwolone rozszerzenie załącznika.")
    if not set(mime_types).issubset(SAFE_ATTACHMENT_MIME_TYPES):
        abort(400, description="Niedozwolony typ MIME załącznika.")
    if not 1 <= max_size_mb <= 25 or not 1 <= max_files <= 10:
        abort(400, description="Nieprawidłowy limit załączników.")
    config.update({
        "type": "file",
        "description": str(form_data.get(prefix + "description", "") or "").strip(),
        "allowed_extensions": extensions,
        "allowed_mime_types": mime_types,
        "max_size_mb": max_size_mb,
        "max_files": max_files,
        "required_if": condition,
        "document_type": str(form_data.get(prefix + "document_type", "submission_attachment") or "submission_attachment").strip(),
        "category": str(form_data.get(prefix + "category", "") or "").strip(),
    })
    definition["fields"] = fields
    form.definition_json = definition


def _update_document_field_labels(form: Form, updates: dict[str, str]) -> None:
    definition = deepcopy(form.definition_json or {})
    labels = dict(definition.get("document_field_labels") or {})
    for field_name, label in updates.items():
        if label:
            labels[field_name] = label
        else:
            labels.pop(field_name, None)
    if labels:
        definition["document_field_labels"] = labels
    else:
        definition.pop("document_field_labels", None)
    fields = [dict(item) if isinstance(item, dict) else item for item in definition.get("fields") or []]
    for field in fields:
        if not isinstance(field, dict):
            continue
        name = str(field.get("name") or field.get("id") or "").strip()
        if name not in updates:
            continue
        if updates[name]:
            field["document_label"] = updates[name]
        else:
            field.pop("document_label", None)
    if fields:
        definition["fields"] = fields
    form.definition_json = definition


def format_json(value) -> str:
    import json

    return json.dumps(value or {}, ensure_ascii=False, indent=2)
