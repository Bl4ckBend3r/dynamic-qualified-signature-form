from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from flask import current_app, flash, g, jsonify, redirect, render_template, request, url_for
from jinja2 import TemplateError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from form_loader import EMAIL_REGEX
from models import EmailLog, PlatformMailTemplate, SystemMailSettings
from services.admin_login_rate_limit_service import LoginRateLimitPolicy
from services.mail_layout_spec import FONT_STACKS, editor_spec, layout_revision, normalize_layout, parse_layout_form
from services.mail_settings_service import diagnose_smtp_error
from services.platform_mail_versions import PlatformMailVersionService
from services.mail_template_service import html_to_text, sanitize_content_html
from services.system_mail_registry import SYSTEM_MAIL_BY_ID, SYSTEM_MAIL_TYPES, SystemMailTemplateError

from . import (
    bp,
    db_session_factory,
    ensure_form_access,
    list_active_logos,
    login_required,
    permission_required,
)


@bp.route("/mail-settings", methods=["GET", "POST"])
@login_required
@permission_required("can_manage_site")
def system_mail_settings():
    service = current_app.extensions["services"].mail_settings_service
    with db_session_factory()() as db:
        settings = db.execute(select(SystemMailSettings).order_by(SystemMailSettings.id)).scalars().first()
        template = db.execute(
            select(PlatformMailTemplate).where(PlatformMailTemplate.template_type == "submission_received")
        ).scalar_one_or_none()
        if request.method == "POST":
            if errors := service.system_smtp_errors(request.form):
                for message in errors:
                    flash(message, "error")
                return redirect(url_for("admin.system_mail_settings"))
            settings = settings or service.get_or_create_system_settings(db)
            service.update_system(settings, request.form, updated_by_user_id=g.admin_user.id)
            subject = request.form.get("template_subject", "").strip()
            html_body = sanitize_content_html(request.form.get("template_html_body", "").strip())
            text_body = request.form.get("template_text_body", "").strip()
            # The page no longer edits the confirmation (the system message editor does); older clients may
            # still send these fields. Absent fields must not blank an existing message. Empty fields with
            # no own template mean "keep the default from files": an empty row would stop every confirmation.
            sends_template = "template_subject" in request.form or "template_html_body" in request.form
            if sends_template and (template is not None or subject or html_to_text(html_body).strip() or text_body):
                if template is None:
                    template = PlatformMailTemplate(
                        template_type="submission_received",
                        name="Potwierdzenie otrzymania zgłoszenia",
                    )
                    db.add(template)
                template.subject = subject
                template.html_body = html_body
                template.text_body = text_body
                template.is_active = request.form.get("template_is_active") == "on"
                template.updated_by_user_id = g.admin_user.id
                db.flush()
                PlatformMailVersionService().record_live_change(db, template, user_id=g.admin_user.id, source="smtp_page")
            db.commit()
            flash("Ustawienia wysyłki zostały zapisane.", "success")
            return redirect(url_for("admin.system_mail_settings"))

        settings = settings or SystemMailSettings(smtp_config={}, layout_config={})
        template = template or PlatformMailTemplate(
            template_type="submission_received",
            name="Potwierdzenie otrzymania zgłoszenia",
            subject="",
            html_body="",
            text_body="",
            is_active=False,
        )
        return render_template(
            "admin/mail_settings/edit.html",
            settings=settings,
            smtp=service.public_config(settings.smtp_config),
            layout=service.get_layout(db),
            template=template,
            logos=list_active_logos(db),
            password_is_set=bool(settings.smtp_password_encrypted),
        )

@bp.get("/mail-settings/mails")
@login_required
@permission_required("can_manage_site")
def system_mail_mails():
    # Former intermediate page with two cards; the module menu replaces it. Kept for bookmarks.
    return redirect(url_for("admin.system_mail_templates"), 301)


def _mail_logo_url(logo) -> str:
    """Preview address of a logo on the host used by the administrator, not on a configured public one."""
    path = url_for("public_forms.logo_asset", logo_id=logo.id, filename=logo.filename, _external=False)
    return f"{request.scheme}://{request.host}{path}"


def _submitted_layout(db, stored: dict):
    """Validated form values on top of the saved layout; the footer text never comes from this form."""
    logo_ids = {logo.id for logo in list_active_logos(db)}
    if stored.get("logo_id"):
        # A logo switched off after saving is not sent, but must not block saving other settings.
        logo_ids.add(stored["logo_id"])
    return parse_layout_form(request.form, logo_ids=logo_ids)


def _layout_json(status: int = 200, **payload):
    response = jsonify(ok=status < 400, **payload)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/mail-settings/layout", methods=["GET", "POST"])
@login_required
@permission_required("can_manage_site")
def system_mail_layout():
    services = current_app.extensions["services"]
    service = services.mail_settings_service

    with db_session_factory()() as db:
        settings = db.execute(select(SystemMailSettings).order_by(SystemMailSettings.id)).scalars().first()
        stored = dict(settings.layout_config or {}) if settings else {}
        if request.method == "POST":
            values, errors = _submitted_layout(db, stored)
            if errors:
                if _wants_json():
                    return _layout_json(422, errors=errors, error="Popraw zaznaczone ustawienia.")
                for message in dict.fromkeys(errors.values()):
                    flash(message, "error")
                return redirect(url_for("admin.system_mail_layout"))
            revision = request.form.get("base_revision", "")
            if revision and revision != layout_revision(stored) and request.form.get("overwrite") != "1":
                message = "Układ został w międzyczasie zmieniony przez inną osobę."
                if _wants_json():
                    return _layout_json(409, conflict=True, error=message)
                flash(message, "error")
                return redirect(url_for("admin.system_mail_layout"))
            settings = settings or service.get_or_create_system_settings(db)
            settings.layout_config = {**stored, **values}
            settings.updated_by_user_id = g.admin_user.id
            new_revision = layout_revision(settings.layout_config)
            db.commit()
            if _wants_json():
                return _layout_json(revision=new_revision)
            flash("Układ wiadomości został zapisany.", "success")
            return redirect(url_for("admin.system_mail_layout"))

        layout = normalize_layout(stored)
        logos = list_active_logos(db)
        preview_service = services.mail_layout_preview_service
        footer = preview_service.global_footer(db)
        try:
            preview = preview_service.render(
                db, mail_type_id="submission_received", layout=layout, logo_url_builder=_mail_logo_url)
        except TemplateError:
            preview = {"html": "", "subject": ""}
        return render_template(
            "admin/mail_settings/layout.html",
            layout=layout,
            revision=layout_revision(stored),
            spec=editor_spec(),
            fonts=[(key, name) for key, (name, _stack) in FONT_STACKS.items()],
            logos=logos,
            missing_logo=bool(layout["logo_id"]) and layout["logo_id"] not in {logo.id for logo in logos},
            mail_types=SYSTEM_MAIL_TYPES,
            preview_html=preview["html"],
            preview_subject=preview["subject"],
            footer=footer,
            footer_frame=preview_service.footer_frame(footer, layout, _mail_logo_url),
        )


@bp.post("/mail-settings/layout/preview")
@login_required
@permission_required("can_manage_site")
def system_mail_layout_preview():
    """Render unsaved values. The session is only read and always rolled back."""
    mail_type_id = request.form.get("mail_type", "submission_received")
    if mail_type_id not in SYSTEM_MAIL_BY_ID:
        return _layout_json(422, error="Nieznany rodzaj wiadomości.")
    services = current_app.extensions["services"]
    with db_session_factory()() as db:
        try:
            stored = services.mail_settings_service.get_layout(db)
            values, errors = _submitted_layout(db, stored)
            if errors:
                return _layout_json(422, errors=errors, error="Popraw zaznaczone ustawienia.")
            preview = services.mail_layout_preview_service.render(
                db, mail_type_id=mail_type_id, layout={**stored, **values}, logo_url_builder=_mail_logo_url)
        except (TemplateError, SystemMailTemplateError) as exc:
            current_app.logger.warning("mail_layout_preview_failed type=%s error=%s", mail_type_id, type(exc).__name__)
            return _layout_json(422, error="Nie można wyświetlić tej wiadomości. Sprawdź treść jej szablonu.")
        finally:
            db.rollback()
    return _layout_json(html=preview["html"], subject=preview["subject"])


@bp.post("/mail-settings/test")
@login_required
@permission_required("can_manage_site")
def system_mail_settings_test():
    service = current_app.extensions["services"].mail_settings_service
    with db_session_factory()() as db:
        settings = db.execute(select(SystemMailSettings).order_by(SystemMailSettings.id)).scalars().first()
        if not settings:
            flash("Najpierw zapisz domyślną konfigurację SMTP.", "error")
            return redirect(url_for("admin.system_mail_settings"))
        config = service.resolve_smtp(db, type("SystemForm", (), {"mail_mode": "system"})(), current_app.config)
        try:
            service.test_connection(config or {})
        except Exception as exc:
            diagnostic = diagnose_smtp_error(exc)
            _log_smtp_failure(config or {}, form=None, diagnostic=diagnostic)
            _save_smtp_attempt(db, form=None, status="failed", diagnostic=diagnostic)
            flash(diagnostic.administrator_message, "error")
        else:
            _log_smtp_success(config or {}, form=None)
            if _save_smtp_attempt(db, form=None, status="sent"):
                flash("Połączenie SMTP zakończyło się powodzeniem. Nie wysłano wiadomości.", "success")
            else:
                flash(
                    "Połączenie SMTP działa, ale nie udało się zapisać logu testu. "
                    "Sprawdź migracje bazy danych.",
                    "error",
                )
    return redirect(url_for("admin.system_mail_settings"))


@bp.post("/mail-settings/test-email")
@login_required
@permission_required("can_manage_site")
def system_mail_settings_test_email():
    settings_service = current_app.extensions["services"].mail_settings_service
    dispatch_service = current_app.extensions["services"].mail_dispatch_service
    with db_session_factory()() as db:
        settings = db.execute(select(SystemMailSettings).order_by(SystemMailSettings.id)).scalars().first()
        if not settings:
            flash("Najpierw zapisz domyślną konfigurację SMTP.", "error")
            return redirect(url_for("admin.system_mail_settings"))
        config = settings_service.resolve_smtp(
            db,
            type("SystemForm", (), {"mail_mode": "system"})(),
            current_app.config,
        )
        recipient = str(g.admin_user.email or "").strip()
        try:
            if not recipient:
                raise ValueError("Brak adresu e-mail administratora.")
            footer = dispatch_service.mail_footer_resolver.resolve(db, mail_type="system")
            logo_url, inline_images = dispatch_service.footer_logo_for_email(db, footer)
            footer_html = dispatch_service.build_footer(footer, logo_url=logo_url)
            html_body = (
                "<html><body><p>To jest testowa wiadomość konfiguracji SMTP.</p>"
                f'<footer class="mail-footer">{footer_html}</footer></body></html>'
            )
            sender = dispatch_service.smtp_sender or getattr(dispatch_service.notification_service, "smtp_sender", None)
            if sender is None:
                raise RuntimeError("Brak adaptera SMTP.")
            sender(
                **(config or {}),
                to_emails=[recipient],
                subject="Test konfiguracji SMTP",
                html_body=html_body,
                text_body="To jest testowa wiadomość konfiguracji SMTP.",
                inline_images=inline_images,
            )
        except Exception as exc:
            diagnostic = diagnose_smtp_error(exc)
            _log_smtp_failure(config or {}, form=None, diagnostic=diagnostic)
            _save_smtp_attempt(
                db,
                form=None,
                status="failed",
                diagnostic=diagnostic,
                to_email=recipient,
                subject="Testowa wiadomość SMTP",
            )
            flash(diagnostic.administrator_message, "error")
        else:
            _log_smtp_success(config or {}, form=None)
            saved = _save_smtp_attempt(
                db,
                form=None,
                status="sent",
                to_email=recipient,
                subject="Testowa wiadomość SMTP",
                success_message="Wiadomość testowa SMTP została wysłana.",
            )
            if saved:
                flash(f"Wysłano wiadomość testową SMTP do {recipient}.", "success")
            else:
                flash(
                    "Wiadomość testowa SMTP została wysłana, ale nie udało się "
                    "zapisać logu testu. Sprawdź migracje bazy danych.",
                    "error",
                )
    return redirect(url_for("admin.system_mail_settings"))


def _wants_json() -> bool:
    return request.accept_mimetypes.best_match(["text/html", "application/json"]) == "application/json"


def _form_mail_result(form_id: int, *, ok: bool, category: str, message: str, status: int = 200):
    """One answer for the tab script (JSON) and for a plain form post (flash and redirect)."""
    if not _wants_json():
        flash(message, "success" if ok else "error")
        return redirect(url_for("admin.form_edit", form_id=form_id, tab="emails"))
    response = jsonify(ok=ok, category=category, message=message,
                       tested_at=datetime.now(ZoneInfo("Europe/Warsaw")).strftime("%d.%m.%Y, %H:%M"))
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    if status == 429:
        response.headers["Retry-After"] = "60"
    return response


def _form_mail_test_allowed(db, form_id: int, scope: str, policy: LoginRateLimitPolicy) -> bool:
    """Persistent limit per administrator and form, shared by all application workers."""
    allowed = current_app.extensions["services"].admin_login_rate_limit_service.consume_request(
        db, client_address=f"user:{g.admin_user.id}", scope=f"{scope}:{form_id}", policy=policy,
    )
    db.commit()
    return allowed


def _run_form_mail_test(form_id: int, *, scope: str, policy: LoginRateLimitPolicy, attempt, success: str,
                        to_email: str = "", subject: str = "Test połączenia SMTP", log_message: str = ""):
    """Run one diagnostic on the *saved* configuration. Never stores form settings."""
    services = current_app.extensions["services"]
    settings_service = services.mail_settings_service
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, manage=True)
        problem = services.form_email_settings_service.configuration_problem(db, form, current_app.config)
        if problem:
            return _form_mail_result(form_id, ok=False, category="configuration", message=problem)
        if not _form_mail_test_allowed(db, form_id, scope, policy):
            return _form_mail_result(
                form_id, ok=False, category="limit", status=429,
                message="Wykonano zbyt wiele testów. Odczekaj chwilę i spróbuj ponownie.",
            )
        config = settings_service.resolve_smtp(db, form, current_app.config)
        values = {
            "form": form, "to_email": to_email, "subject": subject,
            "config_fingerprint": settings_service.config_fingerprint(db, form, current_app.config),
        }
        try:
            attempt(services, config)
        except Exception as exc:
            diagnostic = diagnose_smtp_error(exc)
            _log_smtp_failure(config, form=form, diagnostic=diagnostic)
            _save_smtp_attempt(db, status="failed", diagnostic=diagnostic, **values)
            return _form_mail_result(
                form_id, ok=False, category=diagnostic.category, message=diagnostic.administrator_message)
        _log_smtp_success(config, form=form)
        if log_message:
            values["success_message"] = log_message
        if not _save_smtp_attempt(db, status="sent", **values):
            success += " Nie udało się jednak zapisać wyniku testu."
        return _form_mail_result(form_id, ok=True, category="success", message=success)


@bp.post("/forms/<int:form_id>/mail-settings/test")
@login_required
def form_mail_settings_test(form_id: int):
    return _run_form_mail_test(
        form_id,
        scope="form_smtp_test",
        policy=LoginRateLimitPolicy(short_attempts=6, long_attempts=60),
        attempt=lambda services, config: services.mail_settings_service.test_connection(config),
        success="Połączenie SMTP zakończyło się powodzeniem. Nie wysłano wiadomości.",
    )


@bp.post("/forms/<int:form_id>/mail-settings/test-email")
@login_required
def form_mail_settings_test_email(form_id: int):
    """Send one fixed, clearly marked message: no submission, workflow or participant data."""
    recipient = str(request.form.get("test_recipient") or "").strip()
    if len(recipient) > 255 or not EMAIL_REGEX.fullmatch(recipient):
        with db_session_factory()() as db:
            ensure_form_access(db, form_id, manage=True)
        return _form_mail_result(
            form_id, ok=False, category="recipient", status=422,
            message="Podaj poprawny adres e-mail, na który wysłać wiadomość testową.",
        )
    text = (
        "To jest wiadomość testowa wysłana ręcznie przez administratora formularzy. "
        "Sprawdza konfigurację poczty. Nie dotyczy żadnego zgłoszenia i nie wymaga odpowiedzi."
    )
    subject = "[TEST] Sprawdzenie konfiguracji poczty formularza"

    def send(services, config):
        dispatch = services.mail_dispatch_service
        sender = dispatch.smtp_sender or getattr(dispatch.notification_service, "smtp_sender", None)
        if sender is None:
            raise RuntimeError("Brak adaptera SMTP.")
        sender(**config, to_emails=[recipient], subject=subject,
               html_body=f"<html><body><p>{text}</p></body></html>", text_body=text,
               inline_images=[], attachments=[])

    return _run_form_mail_test(
        form_id,
        scope="form_test_email",
        policy=LoginRateLimitPolicy(short_attempts=3, long_attempts=20),
        attempt=send,
        success=f"Wysłano wiadomość testową na adres {recipient}.",
        to_email=recipient,
        subject=subject,
        log_message="Wiadomość testowa SMTP została wysłana.",
    )


def _smtp_error_message(exc: Exception) -> str:
    return diagnose_smtp_error(exc).administrator_message


def _log_smtp_attempt(
    db,
    *,
    form,
    status: str,
    diagnostic=None,
    to_email: str = "",
    subject: str = "Test połączenia SMTP",
    success_message: str = "Połączenie SMTP zakończyło się powodzeniem.",
    config_fingerprint: str = "",
) -> None:
    administrator_message = (
        diagnostic.administrator_message
        if diagnostic
        else success_message
    )
    db.add(
        EmailLog(
            form_id=getattr(form, "id", None),
            public_submission_id="",
            to_email=to_email,
            subject=subject,
            status=status,
            event_type="smtp_test",
            # Opaque digest of the tested configuration; shows later whether the result still applies.
            text_body=config_fingerprint,
            error_type=diagnostic.error_type if diagnostic else "",
            administrator_message=administrator_message,
            error_message=administrator_message if diagnostic else "",
            sent_by_id=g.admin_user.id,
        )
    )


def _save_smtp_attempt(db, **values) -> bool:
    try:
        _log_smtp_attempt(db, **values)
        db.commit()
        return True
    except SQLAlchemyError:
        db.rollback()
        current_app.logger.exception(
            "Nie udało się zapisać logu testu SMTP. "
            "Sprawdź migracje tabeli email_logs."
        )
        return False


def _smtp_log_values(config) -> tuple[str, int, bool, bool, int]:
    return (
        str(config.get("smtp_host") or config.get("host") or "").strip(),
        int(config.get("smtp_port") or config.get("port") or 587),
        bool(config.get("use_tls")),
        bool(config.get("use_ssl")),
        int(config.get("timeout") or current_app.config.get("SMTP_TIMEOUT", 10)),
    )


def _log_smtp_failure(config, *, form, diagnostic) -> None:
    host, port, use_tls, use_ssl, timeout = _smtp_log_values(config)
    current_app.logger.warning(
        "smtp_connection_test_failed error_type=%s host=%s port=%s tls=%s ssl=%s timeout=%s form_id=%s",
        diagnostic.error_type,
        host,
        port,
        use_tls,
        use_ssl,
        timeout,
        getattr(form, "id", None),
    )


def _log_smtp_success(config, *, form) -> None:
    host, port, use_tls, use_ssl, timeout = _smtp_log_values(config)
    current_app.logger.info(
        "smtp_connection_test_succeeded host=%s port=%s tls=%s ssl=%s timeout=%s form_id=%s",
        host,
        port,
        use_tls,
        use_ssl,
        timeout,
        getattr(form, "id", None),
    )
