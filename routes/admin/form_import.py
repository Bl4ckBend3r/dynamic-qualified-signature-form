"""Form creation wizard: import a file, review detected fields, configure and save a draft."""
from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path

from flask import abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, url_for
from sqlalchemy import select

from models import Form, SystemMailSettings
from services.admin_form_service import normalize_admin_form_definition, validate_admin_form_config
from services.form_import_samples import SAMPLES
from services.form_import_service import (
    DEFAULT_LABEL_BACKGROUND,
    DEFAULT_LABEL_COLOR,
    SETTINGS_SUBMITTED_FLAG,
    FormImportError,
)
from services.form_import_store import (
    FormImportStore,
    ImportAlreadyCompleted,
    ImportInProgress,
    ImportNotFound,
)
from services.logo_service import list_selectable_logos
from services.site_document_service import get_form_import_instruction

from . import bp, db_session_factory, login_required, normalize_slug, permission_required

IMPORT_ENDPOINTS = frozenset({"admin.forms_upload", "admin.form_import_analyze", "admin.form_import_create"})
FORM_DATA_MARGIN_BYTES = 256 * 1024
FIELD_TYPE_LABELS = {
    "text": "Tekst", "textarea": "Tekst wielowierszowy", "email": "E-mail", "tel": "Telefon",
    "phone": "Telefon", "number": "Liczba", "date": "Data", "time": "Godzina", "pesel": "PESEL",
    "select": "Lista rozwijana", "radio": "Jedna odpowiedź", "checkbox": "Pola wyboru",
    "section": "Nagłówek sekcji", "static_text": "Tekst informacyjny", "repeatable_group": "Grupa powtarzalna",
    "training_selection": "Wybór szkoleń", "file": "Plik", "attachment": "Załącznik",
}


def _limit_import_request_size() -> None:
    """Reject oversized import requests before the CSRF check parses the body."""
    if request.endpoint in IMPORT_ENDPOINTS and request.method == "POST":
        service = current_app.extensions["services"].form_import_service
        request.max_content_length = service.max_bytes + FORM_DATA_MARGIN_BYTES


# Runs before ``auth.load_current_user``, which reads ``request.form`` for CSRF.
bp.before_request(_limit_import_request_size)
bp.before_request_funcs[None].insert(0, bp.before_request_funcs[None].pop())


def _service():
    return current_app.extensions["services"].form_import_service


def _store() -> FormImportStore:
    return FormImportStore(
        Path(current_app.config["TEMP_DIR"]) / "form_imports",
        ttl_seconds=int(current_app.config.get("FORM_IMPORT_TTL_MINUTES", 120)) * 60,
    )


def _json_error(message: str, status: int, **extra):
    return jsonify({"ok": False, "error": message, **extra}), status


def _render_wizard(status: int = 200):
    with db_session_factory()() as db:
        system_mail = db.execute(select(SystemMailSettings).order_by(SystemMailSettings.id)).scalars().first()
        system_mail_configured = bool(
            (system_mail and (system_mail.smtp_config or {}).get("host")) or current_app.config.get("SMTP_HOST")
        )
        html = render_template(
            "admin/forms/upload.html",
            import_instruction=get_form_import_instruction(db),
            logos=list_selectable_logos(db, g.admin_user, None),
            limits=_service().limits(),
            field_type_labels=FIELD_TYPE_LABELS,
            default_label_color=DEFAULT_LABEL_COLOR,
            default_label_background=DEFAULT_LABEL_BACKGROUND,
            public_url_template=url_for("public_forms.form_page", slug="__slug__", _external=True),
            system_mail_configured=system_mail_configured,
            settings_flag=SETTINGS_SUBMITTED_FLAG,
        )
    return html, status


@bp.route("/forms/upload", methods=["GET", "POST"])
@login_required
@permission_required("can_manage_site")
def forms_upload():
    if request.method == "GET":
        return _render_wizard()
    return _legacy_single_step_upload()


def _legacy_single_step_upload():
    """Create a form from one POST with all settings (no-JavaScript fallback and API compatibility)."""
    service = _service()
    uploaded_file = request.files.get("form_file")
    if not uploaded_file or not uploaded_file.filename:
        flash("Wybierz plik formularza.", "error")
        return _render_wizard(400)
    suffix = Path(uploaded_file.filename).suffix.lower()
    if suffix not in {".json", ".html", ".htm", ".docx"}:
        flash("Dozwolone formaty to JSON, HTML i DOCX.", "error")
        return _render_wizard(400)
    try:
        form_definition = service.legacy_definition(uploaded_file.read(service.max_bytes + 1), uploaded_file.filename)
        if not isinstance(form_definition.get("workflow"), dict):
            form_definition = current_app.extensions["services"].form_config_service.build_new_draft_workflow(form_definition)
        form_definition = normalize_admin_form_definition(form_definition)
        validation_errors = validate_admin_form_config(form_definition)
        if validation_errors:
            raise ValueError("; ".join(validation_errors))
    except Exception as exc:
        current_app.logger.warning("form_import_rejected format=%s error=%s", suffix.lstrip("."), type(exc).__name__)
        message = str(exc).strip()
        if suffix == ".docx" and "Nie wykryto" not in message and not isinstance(exc, FormImportError):
            message = (
                "Nie udało się odczytać pól z DOCX. Użyj etykiet zakończonych dwukropkiem, "
                "pustych linii do wypełnienia albo znaczników {{ nazwa_pola }}."
            )
        flash(message or "Plik nie zawiera poprawnej definicji formularza.", "error")
        return _render_wizard(400)

    slug = normalize_slug(
        request.form.get("slug", "").strip() or form_definition.get("slug") or Path(uploaded_file.filename).stem
    )
    with db_session_factory()() as db:
        if db.execute(select(Form.id).where(Form.slug == slug)).first():
            flash("Formularz o takim slugu już istnieje.", "error")
            return _render_wizard(400)
        settings_errors = service.validate_settings(db, g.admin_user, request.form)
        setting_messages = [
            error["message"] for step in ("mail", "appearance") for error in settings_errors.get(step, [])
        ]
        if setting_messages:
            for message in setting_messages[:5]:
                flash(message, "error")
            return _render_wizard(400)
        try:
            created = service.create_form(
                db, actor=g.admin_user, definition=form_definition, form_data=request.form,
                slug=slug, source_format=suffix.lstrip("."),
            )
        except FormImportError as exc:
            if exc.status == 403:
                abort(403)
            flash(str(exc), "error")
            return _render_wizard(400)
    flash("Formularz został wgrany, a pola zostały wykryte.", "success")
    return redirect(url_for("admin.form_fields", form_id=created.form_id, form_version_id=created.version_id))


@bp.post("/forms/import/analyze")
@login_required
@permission_required("can_manage_site")
def form_import_analyze():
    service = _service()
    uploaded = request.files.get("form_file")
    if not uploaded or not uploaded.filename:
        return _json_error("Wybierz plik formularza.", 400)
    try:
        payload = service.analyze(uploaded.read(service.max_bytes + 1), uploaded.filename)
    except FormImportError as exc:
        return _json_error(str(exc), exc.status)
    except Exception as exc:  # Never log document content; the type is enough to diagnose.
        current_app.logger.warning("form_import_analysis_failed error=%s", type(exc).__name__)
        return _json_error("Nie udało się przeanalizować pliku. Sprawdź, czy nie jest uszkodzony.", 422)
    token = _store().create(g.admin_user.id, payload)
    return jsonify({"ok": True, **service.client_view(payload, token)})


@bp.get("/forms/import/slug")
@login_required
@permission_required("can_manage_site")
def form_import_slug():
    with db_session_factory()() as db:
        status = _service().slug_status(db, request.args.get("slug", ""))
    status["public_url"] = (
        url_for("public_forms.form_page", slug=status["slug"], _external=True) if status["slug"] else ""
    )
    return jsonify(status)


@bp.post("/forms/import/<token>/create")
@login_required
@permission_required("can_manage_site")
def form_import_create(token: str):
    service = _service()
    store = _store()
    user_id = g.admin_user.id
    try:
        record = store.load(token, user_id)
    except ImportAlreadyCompleted as done:
        return _json_error("Formularz z tego importu został już utworzony.", 409, redirect=done.result.get("redirect", ""))
    except ImportInProgress as exc:
        return _json_error(str(exc), 409)
    except ImportNotFound as exc:
        return _json_error(str(exc), 410)
    payload = record["payload"]

    step_errors: dict[str, list[dict[str, str]]] = {}
    try:
        reviewed = json.loads(request.form.get("fields_json") or "null")
    except ValueError:
        reviewed = "invalid"
    if not isinstance(reviewed, list):
        return _json_error("Lista pól jest nieczytelna. Odśwież stronę i spróbuj ponownie.", 400, step="fields")
    definition, row_errors, definition_errors = service.assemble(payload, reviewed)
    field_messages = [{"field": "fields", "message": message} for message in definition_errors]
    if row_errors:
        field_messages.insert(0, {"field": "fields", "message": "Popraw oznaczone wiersze w tabeli pól."})
    if payload["format"] != "json" and request.form.get("fields_verified") != "on":
        field_messages.append({
            "field": "fields_verified",
            "message": "Potwierdź, że sprawdzono pola wykryte automatycznie.",
        })
    if field_messages:
        step_errors["fields"] = field_messages
    with db_session_factory()() as db:
        step_errors.update(service.validate_settings(db, g.admin_user, request.form))
        slug = service.slug_status(db, request.form.get("slug", ""))["slug"]
    if step_errors or definition is None:
        return jsonify({"ok": False, "steps": step_errors, "row_errors": row_errors}), 422

    try:
        record = store.claim(token, user_id)
    except ImportAlreadyCompleted as done:
        return _json_error("Formularz z tego importu został już utworzony.", 409, redirect=done.result.get("redirect", ""))
    except ImportInProgress as exc:
        return _json_error(str(exc), 409)
    except ImportNotFound as exc:
        return _json_error(str(exc), 410)
    try:
        with db_session_factory()() as db:
            created = service.create_form(
                db, actor=g.admin_user, definition=definition, form_data=request.form,
                slug=slug, source_format=payload["format"],
            )
    except FormImportError as exc:
        store.release(token)
        field = {"basic": "slug", "appearance": "logo_id"}.get(exc.step, exc.step)
        return jsonify({"ok": False, "steps": {exc.step: [{"field": field, "message": str(exc)}]}}), exc.status
    except Exception as exc:
        store.release(token)
        current_app.logger.error("form_import_create_failed error=%s", type(exc).__name__)
        return _json_error("Nie udało się zapisać formularza. Żadne zmiany nie zostały zapisane. Spróbuj ponownie.", 500)
    target = url_for("admin.form_fields", form_id=created.form_id, form_version_id=created.version_id)
    store.complete(token, record, {"form_id": created.form_id, "redirect": target})
    flash("Formularz został utworzony jako wersja robocza. Opublikuj wersję, gdy będzie gotowa.", "success")
    return jsonify({"ok": True, "redirect": target, "form_id": created.form_id})


@bp.post("/forms/import/<token>/cancel")
@login_required
@permission_required("can_manage_site")
def form_import_cancel(token: str):
    try:
        discarded = _store().discard(token, g.admin_user.id)
    except ImportNotFound:
        discarded = False
    return jsonify({"ok": True, "discarded": discarded})


@bp.get("/forms/import/samples/<sample>")
@login_required
@permission_required("can_manage_site")
def form_import_sample(sample: str):
    if sample not in SAMPLES:
        abort(404)
    filename, mimetype, builder = SAMPLES[sample]
    return send_file(BytesIO(builder()), mimetype=mimetype, as_attachment=True, download_name=filename)
