"""Platform messages: management centre, editor, versions, preview, import/export and test sending.

Business logic lives in ``services.system_mail_catalog``, ``services.platform_mail_versions`` and
``services.mail_template_validation``. Every route requires ``can_manage_site``; every POST passes the
admin CSRF check of the blueprint. Preview, validation, import analysis and export never write.
"""
from __future__ import annotations

import html
import io
import json
import re
import zipfile
from pathlib import PurePosixPath
from types import SimpleNamespace

from flask import abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, url_for
from jinja2 import TemplateError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from models import MailTemplate, SystemMailSettings, User
from services.admin_login_rate_limit_service import LoginRateLimitPolicy
from services.mail_layout_preview_service import SCENARIOS
from services.mail_settings_service import diagnose_smtp_error
from services.mail_template_service import (
    MailImportError, extract_body_html, generate_text_from_html, import_mail_template_zip,
    sanitize_content_html,
)
from services.mail_template_validation import required_links, standard_contexts, summary, validate_template, variable_catalog
from services.platform_mail_versions import (
    PlatformMailVersionService, VersionConflict, diff_tokens, version_payload,
)
from services.system_mail_catalog import (
    CATEGORIES, CATEGORY_ORDER, SORTS, catalog, describe_source, filter_items, stats, usage,
)
from services.system_mail_registry import SYSTEM_MAIL_BY_ID, SystemMailTemplateError, load_default_template, system_mail_variables

from . import bp, db_session_factory, ensure_form_access, list_active_logos, login_required, permission_required
from .mail_settings import _log_smtp_failure, _log_smtp_success, _mail_logo_url, _save_smtp_attempt

versions = PlatformMailVersionService()
EXPORT_FORMAT = "platform-mail-template"
MAX_IMPORT_BYTES = 2 * 1024 * 1024
TEST_POLICY = LoginRateLimitPolicy(short_attempts=3, long_attempts=20)
LIST_ARGS = ("q", "category", "source", "recipient", "trigger", "state", "policy", "validation", "draft", "sort")


def _json(status: int = 200, **payload):
    response = jsonify(ok=status < 400, **payload)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


def _mail_type(mail_type_id: str):
    mail_type = SYSTEM_MAIL_BY_ID.get(mail_type_id)
    if mail_type is None:
        abort(404)
    return mail_type


def _submitted() -> dict[str, str]:
    return {key: str(request.form.get(key) or "") for key in ("subject", "html_body", "text_body")}


def _contexts(mail_type_id: str) -> list[dict]:
    return standard_contexts(mail_type_id)


def _validate(mail_type_id: str, content: dict[str, str]) -> dict:
    return summary(validate_template(mail_type_id, subject=content["subject"], html_body=content["html_body"],
                                     text_body=content["text_body"], contexts=_contexts(mail_type_id)))


def _template_for(mail_type_id: str, content: dict[str, str], live=None):
    """Editor content shaped like the object the dispatcher sends (title and action wording included)."""
    default = load_default_template(mail_type_id)
    return SimpleNamespace(
        name=getattr(live, "name", "") or default.content_title or SYSTEM_MAIL_BY_ID[mail_type_id].name,
        content_title="", subject=content["subject"], html_body=sanitize_content_html(content["html_body"]),
        text_body=content["text_body"], mail_action_text_template=default.mail_action_text_template,
        mail_action_link_label_template=default.mail_action_link_label_template,
        context_defaults=default.context_defaults, is_active=True,
    )


def _overrides() -> dict[str, str]:
    try:
        raw = json.loads(request.form.get("sample_values") or "{}")
    except ValueError:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(key)[:64]: str(value)[:200] for key, value in list(raw.items())[:40] if isinstance(value, (str, int, float))}


def _render_preview(db, mail_type_id: str, content: dict[str, str], *, scenario: str = "standard", overrides=None, live=None):
    services = current_app.extensions["services"]
    layout = services.mail_settings_service.get_layout(db)
    return services.mail_layout_preview_service.render(
        db, mail_type_id=mail_type_id, layout=layout, logo_url_builder=_mail_logo_url,
        template=_template_for(mail_type_id, content, live), scenario=scenario if scenario in SCENARIOS else "standard",
        overrides=overrides,
    )


def _list_url(args) -> str:
    kept = {key: value for key, value in args.items() if key in LIST_ARGS and value}
    return url_for("admin.system_mail_templates", **kept)


@bp.get("/mail-settings/system-templates")
@login_required
@permission_required("can_manage_site")
def system_mail_templates():
    with db_session_factory()() as db:
        items = catalog(db)
    shown, applied = filter_items(items, request.args)
    return render_template(
        "admin/mail_settings/system_templates.html",
        items=shown, all_items=items, stats=stats(items), applied=applied,
        categories=[name for name in CATEGORY_ORDER if name in set(CATEGORIES.values())],
        is_filtered=any(value for key, value in applied.items() if key != "sort"),
        sorts=SORTS, list_query={key: value for key, value in applied.items() if value and key != "sort" or key == "sort" and value != "category"},
    )


def smtp_status(db, form=None) -> tuple[bool, str]:
    """Whether a test message can go out, as readable text without secrets.

    Uses the same resolver as the real test send (form server, platform settings, environment fallback),
    so the dialog never promises a send that the server would refuse.
    """
    config = current_app.extensions["services"].mail_settings_service.resolve_smtp(
        db, form if form is not None else SimpleNamespace(mail_mode="system"), current_app.config)
    if not config or not config.get("smtp_host"):
        return False, "Poczta nie jest skonfigurowana — uzupełnij serwer i nadawcę w ustawieniach wysyłki."
    return True, f"Wysyłka przez serwer {config['smtp_host']} jako {config['mail_from']}."


def _editor_context(db, mail_type):
    live = versions.live(db, mail_type.id)
    info = describe_source(mail_type, live)
    draft = versions.draft(db, mail_type.id)
    active = versions.active(db, mail_type.id)
    try:
        default = load_default_template(mail_type.id)
    except SystemMailTemplateError:
        default = None
    if draft is not None:
        content = {"subject": draft.subject, "html_body": draft.html_body, "text_body": draft.text_body}
    elif info.content is not None:
        content = {key: getattr(info.content, key) or "" for key in ("subject", "html_body", "text_body")}
    else:
        content = {"subject": "", "html_body": "", "text_body": ""}
    return live, info, draft, active, default, content


@bp.route("/mail-settings/system-templates/<string:mail_type_id>", methods=["GET", "POST"])
@login_required
@permission_required("can_manage_site")
def system_mail_template_detail(mail_type_id):
    """Editor page. POST keeps the form-without-scripts path: ``save`` publishes, ``restore`` returns to the files."""
    mail_type = _mail_type(mail_type_id)
    error = ""
    with db_session_factory()() as db:
        if request.method == "POST":
            action = request.form.get("action")
            if action == "restore":
                versions.remove_override(db, mail_type_id, user_id=g.admin_user.id)
                db.commit()
                current_app.logger.info("system_mail_template_restored type=%s user_id=%s", mail_type_id, g.admin_user.id)
                flash("Przywrócono domyślny szablon z plików. Poprzednia treść została zachowana w historii.", "success")
                return redirect(url_for("admin.system_mail_template_detail", mail_type_id=mail_type_id))
            if action != "save":
                abort(400)
            content = _submitted()
            result = _validate(mail_type_id, content)
            if result["ok"]:
                versions.save_and_activate(db, mail_type_id, user_id=g.admin_user.id, source="classic", **content)
                db.commit()
                current_app.logger.info("system_mail_template_activated type=%s user_id=%s", mail_type_id, g.admin_user.id)
                flash("Szablon wiadomości został zapisany i aktywowany.", "success")
                return redirect(url_for("admin.system_mail_template_detail", mail_type_id=mail_type_id))
            error = "Popraw błędy: " + " ".join(item["message"] for item in result["issues"] if item["level"] == "error")

        live, info, draft, active, default, content = _editor_context(db, mail_type)
        if error:
            content = _submitted()
        validation = _validate(mail_type_id, content) if default is not None else {"ok": False, "errors": 1, "warnings": 0, "issues": []}
        try:
            preview = _render_preview(db, mail_type_id, content, live=live) if default is not None else None
        except TemplateError:
            preview = None
        services = current_app.extensions["services"]
        settings = db.execute(select(SystemMailSettings).order_by(SystemMailSettings.id)).scalars().first()
        smtp = services.mail_settings_service.public_config(settings.smtp_config if settings else None)
        recipients = [email for (email,) in db.execute(select(User.email).where(User.is_active.is_(True)).order_by(User.email))]
        logos = [{"id": logo.id, "name": logo.name, "insert_url": url_for(
            "public_forms.logo_asset", logo_id=logo.id, filename=logo.filename, _external=True)} for logo in list_active_logos(db)]
        layout_color = services.mail_settings_service.get_layout(db)["primary_color"]
        place = usage(db, mail_type)
        history_count = len(versions.versions(db, mail_type_id))
        variables = system_mail_variables(mail_type_id)
        categories = {}
        for variable in variables:
            categories.setdefault(variable.category, []).append({
                "name": variable.name, "label": variable.description.rstrip("."), "syntax": variable.syntax,
                "example": variable.example, "scope": variable.scope})
        smtp_ready, smtp_summary = smtp_status(db)
        editor_state = {
            "type": mail_type_id, "name": mail_type.name, "content": content,
            "draft": {"id": draft.id, "number": draft.number, "revision": draft.revision} if draft else None,
            "active_number": active.number if active else None,
            "variables": variable_catalog(mail_type_id), "required_links": required_links(mail_type_id) if default else [],
            "scenarios": SCENARIOS, "logos": logos, "validation": validation, "layout_color": layout_color,
            "urls": {name: url_for(f"admin.system_mail_template_{name}", mail_type_id=mail_type_id) for name in (
                "preview", "draft", "activate", "discard", "load_default", "versions", "import", "test_send", "export",
                "remove_override")},
        }
    return render_template(
        "admin/mail_settings/system_template_detail.html",
        mail_type=mail_type, category=CATEGORIES.get(mail_type_id, "Pozostałe"), info=info, live=live, draft=draft,
        active=active, default=default, fields=content, error=error, validation=validation,
        preview_html=preview["html"] if preview else "", preview_subject=preview["subject"] if preview else "",
        preview_text=preview["text"] if preview else "", variable_groups=list(categories.items()), usage=place, smtp_ready=smtp_ready, smtp_summary=smtp_summary,
        smtp=smtp, recipients=recipients, admin_email=g.admin_user.email, history_count=history_count,
        editor_state=editor_state, scenarios=SCENARIOS, list_url=_list_url(request.args),
        policy_required=mail_type.source_policy == "platform_required",
    ), (422 if error else 200)


@bp.post("/mail-settings/system-templates/<string:mail_type_id>/preview")
@login_required
@permission_required("can_manage_site")
def system_mail_template_preview(mail_type_id):
    """Unsaved content through the production renderer with synthetic data. Always rolled back."""
    _mail_type(mail_type_id)
    content = _submitted()
    validation = _validate(mail_type_id, content)
    with db_session_factory()() as db:
        try:
            if not any(item["code"] in {"syntax", "call", "tag", "filter", "test"} for item in validation["issues"]):
                preview = _render_preview(db, mail_type_id, content, scenario=request.form.get("scenario", "standard"),
                                          overrides=_overrides(), live=versions.live(db, mail_type_id))
            else:
                preview = None
        except (TemplateError, SystemMailTemplateError, TypeError, ValueError):
            preview = None
        finally:
            db.rollback()
    if preview is None:
        return _json(422, error="Podgląd jest niedostępny, dopóki szablon zawiera błędy.", validation=validation)
    return _json(html=preview["html"], text=preview["text"], subject=preview["subject"],
                 source_html=preview["source_html"], validation=validation)


def _conflict(exc: VersionConflict):
    draft = exc.draft
    return _json(409, conflict=True, error="Wersja robocza została w międzyczasie zmieniona przez inną osobę.",
                 draft=version_payload(draft) if draft else None)


@bp.post("/mail-settings/system-templates/<string:mail_type_id>/draft")
@login_required
@permission_required("can_manage_site")
def system_mail_template_draft(mail_type_id):
    """Save the draft only: the message sent to recipients does not change."""
    _mail_type(mail_type_id)
    content = _submitted()
    if len(content["subject"]) > 500 or any(len(value) > 200_000 for value in content.values()):
        return _json(422, error="Treść jest zbyt długa.")
    with db_session_factory()() as db:
        try:
            draft = versions.save_draft(
                db, mail_type_id, user_id=g.admin_user.id, base_revision=request.form.get("base_revision", type=int),
                note=request.form.get("note", ""), source=request.form.get("source") if request.form.get("source") in {"import", "restore", "default"} else "editor",
                overwrite=request.form.get("overwrite") == "1", **content)
            db.commit()
        except VersionConflict as exc:
            db.rollback()
            return _conflict(exc)
        payload = version_payload(draft)
    current_app.logger.info("system_mail_draft_saved type=%s version=%s user_id=%s", mail_type_id, payload["number"], g.admin_user.id)
    return _json(draft=payload, validation=_validate(mail_type_id, content))


@bp.post("/mail-settings/system-templates/<string:mail_type_id>/activate")
@login_required
@permission_required("can_manage_site")
def system_mail_template_activate(mail_type_id):
    _mail_type(mail_type_id)
    with db_session_factory()() as db:
        draft = versions.draft(db, mail_type_id)
        if draft is None:
            return _json(409, conflict=True, error="Brak wersji roboczej do aktywacji.")
        validation = _validate(mail_type_id, {"subject": draft.subject, "html_body": draft.html_body, "text_body": draft.text_body})
        if not validation["ok"]:
            return _json(422, error="Wersja zawiera błędy, które blokują aktywację.", validation=validation)
        try:
            version = versions.activate(db, mail_type_id, base_revision=request.form.get("base_revision", type=int) or 0,
                                        user_id=g.admin_user.id, note=request.form.get("note", ""))
            db.commit()
        except VersionConflict as exc:
            db.rollback()
            return _conflict(exc)
        except SQLAlchemyError:
            db.rollback()
            current_app.logger.exception("system_mail_activation_failed type=%s", mail_type_id)
            return _json(500, error="Nie udało się aktywować wersji. Wysyłana treść nie została zmieniona.")
        payload = version_payload(version)
    current_app.logger.info("system_mail_template_activated type=%s version=%s user_id=%s", mail_type_id, payload["number"], g.admin_user.id)
    return _json(version=payload, validation=validation)


@bp.post("/mail-settings/system-templates/<string:mail_type_id>/discard")
@login_required
@permission_required("can_manage_site")
def system_mail_template_discard(mail_type_id):
    _mail_type(mail_type_id)
    with db_session_factory()() as db:
        try:
            versions.discard_draft(db, mail_type_id, base_revision=request.form.get("base_revision", type=int) or 0)
            db.commit()
        except VersionConflict as exc:
            db.rollback()
            return _conflict(exc)
        live, info, _draft, _active, _default, content = _editor_context(db, _mail_type(mail_type_id))
    return _json(content=content)


@bp.post("/mail-settings/system-templates/<string:mail_type_id>/load-default")
@login_required
@permission_required("can_manage_site")
def system_mail_template_load_default(mail_type_id):
    """File content as a new draft (or into the open draft); nothing is activated."""
    _mail_type(mail_type_id)
    try:
        content = versions.default_content(mail_type_id)
    except SystemMailTemplateError:
        return _json(422, error="Pliki domyślne tej wiadomości są niedostępne.")
    return _json(content=content, validation=_validate(mail_type_id, content))


@bp.get("/mail-settings/system-templates/<string:mail_type_id>/versions")
@login_required
@permission_required("can_manage_site")
def system_mail_template_versions(mail_type_id):
    mail_type = _mail_type(mail_type_id)
    with db_session_factory()() as db:
        items = [version_payload(version) for version in versions.versions(db, mail_type_id)]
        live = versions.live(db, mail_type_id)
        info = describe_source(mail_type, live)
    for item in items:
        for key in ("html_body", "text_body"):
            item.pop(key)
    has_active = any(item["status"] == "active" for item in items)
    current = None
    if not has_active and info.content is not None:
        current = {"label": "Wersja sprzed historii" if info.source == "custom" else "Domyślny szablon z plików",
                   "subject": info.content.subject}
    return _json(versions=items, current=current)


@bp.get("/mail-settings/system-templates/<string:mail_type_id>/versions/<int:version_id>")
@login_required
@permission_required("can_manage_site")
def system_mail_template_version(mail_type_id, version_id):
    """One version, its preview and a comparison with the content sent now."""
    mail_type = _mail_type(mail_type_id)
    with db_session_factory()() as db:
        version = versions.get(db, mail_type_id, version_id)
        if version is None:
            abort(404)
        live = versions.live(db, mail_type_id)
        info = describe_source(mail_type, live)
        payload = version_payload(version)
        content = {key: payload[key] for key in ("subject", "html_body", "text_body")}
        current = {key: getattr(info.content, key) or "" for key in content} if info.content is not None else dict.fromkeys(content, "")
        try:
            preview = _render_preview(db, mail_type_id, content, live=live)["html"]
        except (TemplateError, TypeError, ValueError):
            preview = ""
        finally:
            db.rollback()
    return _json(version=payload, preview_html=preview, diff={key: diff_tokens(current[key], content[key]) for key in content})


@bp.post("/mail-settings/system-templates/<string:mail_type_id>/remove-override")
@login_required
@permission_required("can_manage_site")
def system_mail_template_remove_override(mail_type_id):
    _mail_type(mail_type_id)
    with db_session_factory()() as db:
        removed = versions.remove_override(db, mail_type_id, user_id=g.admin_user.id)
        db.commit()
    current_app.logger.info("system_mail_template_restored type=%s user_id=%s", mail_type_id, g.admin_user.id)
    return _json(removed=removed)


@bp.get("/mail-settings/system-templates/<string:mail_type_id>/export")
@login_required
@permission_required("can_manage_site")
def system_mail_template_export(mail_type_id):
    """Template only: subject, content and variable names. No SMTP data, tokens or recipients."""
    mail_type = _mail_type(mail_type_id)
    fmt = request.args.get("format", "json")
    with db_session_factory()() as db:
        source = request.args.get("source", "live")
        draft = versions.draft(db, mail_type_id) if source == "draft" else None
        if draft is not None:
            content = {"subject": draft.subject, "html_body": draft.html_body, "text_body": draft.text_body}
        else:
            info = describe_source(mail_type, versions.live(db, mail_type_id))
            if info.content is None:
                abort(404)
            content = {key: getattr(info.content, key) or "" for key in ("subject", "html_body", "text_body")}
    used = sorted({name for item in variable_catalog(mail_type_id) for name in [item["name"]]
                   if re.search(r"\{[{%][^}]*\b" + re.escape(name) + r"\b", "".join(content.values()))})
    document = {"format": EXPORT_FORMAT, "version": 1, "type": mail_type_id, "name": mail_type.name, **content, "variables": used}
    stem = f"wiadomosc-{mail_type_id}"
    if fmt == "html":
        data, mime, name = content["html_body"].encode("utf-8"), "text/html", f"{stem}.html"
    elif fmt == "txt":
        data, mime, name = content["text_body"].encode("utf-8"), "text/plain", f"{stem}.txt"
    elif fmt == "zip":
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("email.html", content["html_body"])
            archive.writestr("email.txt", content["text_body"])
            archive.writestr("template.json", json.dumps(document, ensure_ascii=False, indent=2))
        data, mime, name = buffer.getvalue(), "application/zip", f"{stem}.zip"
    else:
        data, mime, name = json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8"), "application/json", f"{stem}.json"
    response = send_file(io.BytesIO(data), mimetype=mime, as_attachment=True, download_name=name)
    response.headers["Cache-Control"] = "no-store"
    return response


def _analyse_import(mail_type_id: str, filename: str, raw: bytes) -> dict:
    content, warnings = analyse_mail_file(filename, raw, own_type=mail_type_id)
    return {"content": content, "warnings": warnings, "validation": _validate(mail_type_id, {**content, "subject": content["subject"] or "-"})}


IMPORT_FORMATS = {EXPORT_FORMAT: "type", "form-mail-template": None}


def analyse_mail_file(filename: str, raw: bytes, *, own_type: str | None = None) -> tuple[dict[str, str], list[str]]:
    """Read an uploaded message file into editor content. Stores nothing; shared by both editors.

    Accepts JSON exported from either editor, HTML, a ZIP package and plain text. Unsafe markup is removed
    and reported, external images are dropped, and a missing text version is generated from the content.
    """
    suffix = PurePosixPath(filename.lower()).suffix
    warnings: list[str] = []
    subject = ""
    if suffix == ".json":
        try:
            document = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError):
            raise MailImportError("Plik JSON jest uszkodzony.")
        if not isinstance(document, dict) or document.get("format") not in IMPORT_FORMATS:
            raise MailImportError("To nie jest plik wiadomości wyeksportowany z platformy.")
        if int(document.get("version") or 0) != 1:
            raise MailImportError("Nieobsługiwana wersja formatu pliku.")
        if document.get("format") == "form-mail-template" and own_type is not None:
            warnings.append(f"Plik pochodzi z szablonu formularza („{document.get('name') or 'bez nazwy'}”). Sprawdź zmienne.")
        elif document.get("format") == EXPORT_FORMAT and document.get("type") != own_type:
            warnings.append(f"Plik pochodzi z innej wiadomości („{document.get('name') or document.get('type')}”). Sprawdź zmienne.")
        subject = str(document.get("subject") or "")
        html_body, text_body = str(document.get("html_body") or ""), str(document.get("text_body") or "")
    elif suffix in {".html", ".htm"}:
        html_body, text_body = extract_body_html(raw.decode("utf-8-sig", errors="replace")), ""
    elif suffix == ".zip":
        parsed = import_mail_template_zip(raw)
        html_body, text_body = parsed.body_html, parsed.body_text
        if parsed.assets:
            warnings.append(f"Pominięto {len(parsed.assets)} plików graficznych z paczki. Obrazy wybierz z biblioteki logo.")
    elif suffix == ".txt":
        text_body = raw.decode("utf-8-sig", errors="replace")
        html_body = "".join(f"<p>{html.escape(line.strip())}</p>" for line in text_body.splitlines() if line.strip())
    else:
        raise MailImportError("Obsługiwane pliki: .json, .html, .zip, .txt.")
    cleaned = sanitize_content_html(html_body)
    if re.search(r"(?is)<\s*(script|iframe|object|embed|form|style)\b", html_body):
        warnings.append("Usunięto skrypty i inne niedozwolone elementy.")
    if re.search(r"(?is)<img\b", html_body) and cleaned.count("<img") < len(re.findall(r"(?is)<img\b", html_body)):
        warnings.append("Usunięto obrazy spoza biblioteki logo. Zewnętrzne zasoby nie są pobierane.")
    if not text_body.strip() and cleaned:
        text_body = generate_text_from_html(cleaned)
        warnings.append("Wersję tekstową utworzono z treści.")
    content = {"subject": subject.replace("\r", " ").replace("\n", " ").strip(), "html_body": cleaned, "text_body": text_body.strip()}
    return content, warnings


@bp.post("/mail-settings/system-templates/<string:mail_type_id>/import")
@login_required
@permission_required("can_manage_site")
def system_mail_template_import(mail_type_id):
    """Analyse an uploaded file. Nothing is stored: the editor shows the result as unsaved changes."""
    _mail_type(mail_type_id)
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return _json(422, error="Wybierz plik.")
    raw = upload.read(MAX_IMPORT_BYTES + 1)
    if len(raw) > MAX_IMPORT_BYTES:
        return _json(422, error="Plik jest większy niż 2 MB.")
    try:
        result = _analyse_import(mail_type_id, upload.filename, raw)
    except MailImportError as exc:
        return _json(422, error=str(exc))
    return _json(**result)


@bp.post("/mail-settings/system-templates/<string:mail_type_id>/test-send")
@login_required
@permission_required("can_manage_site")
def system_mail_template_test_send(mail_type_id):
    """Send the edited (also unsaved) content once, marked [TEST], with synthetic data and inert links."""
    _mail_type(mail_type_id)
    services = current_app.extensions["services"]
    recipient = str(request.form.get("recipient") or "").strip().lower()
    content = _submitted()
    validation = _validate(mail_type_id, content)
    if not validation["ok"]:
        return _json(422, error="Popraw błędy w wiadomości przed wysyłką testową.", validation=validation)
    with db_session_factory()() as db:
        if recipient not in allowed_test_recipients(db):
            return _json(422, error="Wiadomość testową można wysłać tylko na adres konta w panelu.")
        if not consume_test_quota(db, f"system_mail_test:{mail_type_id}"):
            return _json(429, error="Wysłano zbyt wiele wiadomości testowych. Odczekaj chwilę.")
        config = services.mail_settings_service.resolve_smtp(db, SimpleNamespace(mail_mode="system"), current_app.config)
        try:
            preview = _render_preview(db, mail_type_id, content, scenario=request.form.get("scenario", "standard"),
                                      overrides=_overrides(), live=versions.live(db, mail_type_id))
        except (TemplateError, TypeError, ValueError):
            return _json(422, error="Nie można przygotować wiadomości dla danych przykładowych.")
        error = deliver_test_message(db, config=config, recipient=recipient, preview=preview, form=None, label=mail_type_id)
        if error:
            return _json(502, error=error)
    return _json(message=f"Wysłano wiadomość testową na adres {recipient}.")


def allowed_test_recipients(db) -> set[str]:
    """Only addresses of active panel accounts may receive a test message, never participants' addresses."""
    return {email.lower() for (email,) in db.execute(select(User.email).where(User.is_active.is_(True)))}


def consume_test_quota(db, scope: str) -> bool:
    allowed = current_app.extensions["services"].admin_login_rate_limit_service.consume_request(
        db, client_address=f"user:{g.admin_user.id}", scope=scope, policy=TEST_POLICY)
    db.commit()
    return allowed


def deliver_test_message(db, *, config, recipient: str, preview: dict, form, label: str) -> str:
    """Send one marked test message through the SMTP adapter; returns an error text for the editor, or ''."""
    services = current_app.extensions["services"]
    subject = ("[TEST] " + preview["subject"])[:500]
    try:
        if not config or not (config.get("smtp_host") or config.get("host")):
            raise RuntimeError("Brak konfiguracji SMTP.")
        dispatch = services.mail_dispatch_service
        sender = dispatch.smtp_sender or getattr(dispatch.notification_service, "smtp_sender", None)
        if sender is None:
            raise RuntimeError("Brak adaptera SMTP.")
        sender(**config, to_emails=[recipient], subject=subject, html_body=preview["source_html"],
               text_body="WIADOMOŚĆ TESTOWA — dane przykładowe, linki nie działają.\n\n" + preview["text"],
               inline_images=[], attachments=[])
    except Exception as exc:  # noqa: BLE001 - the SMTP adapter raises many types; the diagnosis classifies them
        current_app.logger.warning("mail_test_failed template=%s error=%s", label, type(exc).__name__,
                                   extra={"event": "mail_template_test", "operation": "failed"})
        diagnostic = diagnose_smtp_error(exc)
        _log_smtp_failure(config or {}, form=form, diagnostic=diagnostic)
        _save_smtp_attempt(db, form=form, status="failed", diagnostic=diagnostic, to_email=recipient, subject=subject)
        return diagnostic.administrator_message
    _log_smtp_success(config or {}, form=form)
    _save_smtp_attempt(db, form=form, status="sent", to_email=recipient, subject=subject,
                       success_message="Wysłano wiadomość testową szablonu.")
    current_app.logger.info("mail_test_sent template=%s user_id=%s", label, g.admin_user.id,
                            extra={"event": "mail_template_test", "operation": "sent"})
    return ""


@bp.post("/mail-settings/system-templates/<string:mail_type_id>/duplicate")
@login_required
@permission_required("can_manage_site")
def system_mail_template_duplicate(mail_type_id):
    """Copy the content to one form as an inactive form template (only where the policy allows it)."""
    mail_type = _mail_type(mail_type_id)
    if mail_type.source_policy not in {"form_platform_fallback", "form_fallback"}:
        abort(400)
    form_id = request.form.get("form_id", type=int)
    if not form_id:
        abort(400)
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        info = describe_source(mail_type, versions.live(db, mail_type_id))
        if info.content is None:
            abort(409)
        template = MailTemplate(
            form_id=form.id, name=f"Kopia: {mail_type.name}"[:255], template_type=mail_type_id, mail_type="html_text",
            subject=info.content.subject, html_body=info.content.html_body, text_body=info.content.text_body,
            content_html=info.content.html_body, content_text=info.content.text_body, use_platform_layout=True,
            is_active=False,
        )
        db.add(template)
        db.commit()
        template_id = template.id
    flash("Utworzono nieaktywną kopię w szablonach formularza. Aktywuj ją, gdy będzie gotowa.", "success")
    return redirect(url_for("admin.mail_template_edit", form_id=form_id, template_id=template_id))
