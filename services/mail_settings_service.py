from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import socket
import smtplib
import ssl
from dataclasses import dataclass
from typing import Any, Mapping

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select

from form_loader import EMAIL_REGEX
from models import SystemMailSettings
from services.mail_template_service import sanitize_content_html


MAIL_MODES = {"system", "custom", "disabled"}
SMTP_SECURITY_MODES = ("starttls", "ssl", "none")
SMTP_HOST_RE = re.compile(r"^[A-Za-z0-9._-]{1,253}$|^\[[0-9A-Fa-f:.]+\]$")
LOGO_POSITIONS = {"none", "header", "before_content", "after_content"}
LOGO_ALIGNMENTS = {"left", "center", "right"}
DEFAULT_LAYOUT = {
    "platform_name": "Platforma formularzy",
    "primary_color": "#1d2e5b",
    "accent_color": "#c8a35d",
    "footer_html": "",
    "logo_id": None,
    "logo_position": "none",
    "logo_alignment": "center",
    "logo_height_px": 64,
    "body_background": "#f0f1f5",
    "card_background": "#ffffff",
    "light_panel_background": "#f7f3ec",
}
DEFAULT_SMTP_TIMEOUT = 10

SMTP_TIMEOUT_MESSAGE = (
    "Nie udało się połączyć z serwerem SMTP w wyznaczonym czasie. "
    "Sprawdź host, port, firewall oraz dostępność SMTP z serwera aplikacji."
)
SMTP_AUTHENTICATION_MESSAGE = (
    "Nie udało się zalogować do serwera SMTP. "
    "Sprawdź użytkownika, hasło i metodę szyfrowania."
)
SMTP_DNS_MESSAGE = "Nie udało się odnaleźć serwera SMTP. Sprawdź adres hosta SMTP."
SMTP_CONNECTION_REFUSED_MESSAGE = (
    "Serwer SMTP odrzucił połączenie. Sprawdź port i konfigurację serwera SMTP."
)
SMTP_CONNECT_MESSAGE = (
    "Serwer SMTP zgłosił błąd podczas nawiązywania połączenia. "
    "Sprawdź host, port i konfigurację serwera SMTP."
)
SMTP_DISCONNECTED_MESSAGE = (
    "Serwer SMTP przerwał połączenie. Sprawdź dostępność serwera i metodę szyfrowania."
)
SMTP_PROTOCOL_MESSAGE = (
    "Serwer SMTP zwrócił błąd protokołu. Sprawdź konfigurację SMTP i logi techniczne."
)
SMTP_ENCRYPTION_MESSAGE = (
    "Nie udało się zestawić szyfrowanego połączenia z serwerem SMTP. "
    "Sprawdź rodzaj zabezpieczenia, port i certyfikat serwera."
)
SMTP_UNKNOWN_MESSAGE = (
    "Nie udało się połączyć z serwerem SMTP. "
    "Sprawdź adres serwera, port i metodę szyfrowania."
)


@dataclass(frozen=True)
class SMTPErrorDiagnostic:
    error_type: str
    administrator_message: str
    category: str = "connection"


def diagnose_smtp_error(exc: Exception) -> SMTPErrorDiagnostic:
    """Map SMTP/network failures to safe, actionable administrator diagnostics."""
    error_type = type(exc).__name__
    details = str(exc).lower()
    category = "connection"
    if isinstance(exc, ssl.SSLError) or (
        isinstance(exc, smtplib.SMTPNotSupportedError) and "starttls" in details
    ):
        message, category = SMTP_ENCRYPTION_MESSAGE, "encryption"
    elif isinstance(exc, smtplib.SMTPAuthenticationError) or "authentication" in details or "uwierzyteln" in details:
        message, category = SMTP_AUTHENTICATION_MESSAGE, "authentication"
    elif isinstance(exc, socket.gaierror):
        message = SMTP_DNS_MESSAGE
    elif isinstance(exc, ConnectionRefusedError):
        message = SMTP_CONNECTION_REFUSED_MESSAGE
    elif isinstance(exc, (TimeoutError, socket.timeout)):
        message = SMTP_TIMEOUT_MESSAGE
    elif isinstance(exc, smtplib.SMTPConnectError):
        message = SMTP_CONNECT_MESSAGE
    elif isinstance(exc, smtplib.SMTPServerDisconnected):
        message = SMTP_DISCONNECTED_MESSAGE
    elif isinstance(exc, smtplib.SMTPException):
        message = SMTP_PROTOCOL_MESSAGE
    else:
        message = SMTP_UNKNOWN_MESSAGE
    return SMTPErrorDiagnostic(error_type=error_type, administrator_message=message, category=category)


def smtp_security(config: Mapping[str, Any] | None) -> str:
    """Single security choice for the two stored flags; SSL wins, exactly as in the sender."""
    source = config if isinstance(config, Mapping) else {}
    if source.get("use_ssl"):
        return "ssl"
    return "starttls" if source.get("use_tls") else "none"


def mail_form_data(form_data: Mapping[str, Any]) -> dict[str, Any]:
    """Translate the mail choices of the admin UI to the fields MailSettingsService reads.

    The SMTP password is only kept for the custom SMTP mode.
    """
    data = {key: form_data.get(key) for key in form_data.keys()}
    security = str(form_data.get("form_smtp_security") or "").strip()
    if security in SMTP_SECURITY_MODES:
        data["form_smtp_use_tls"] = "on" if security == "starttls" else ""
        data["form_smtp_use_ssl"] = "on" if security == "ssl" else ""
    if str(form_data.get("mail_mode") or "system") != "custom":
        data.pop("form_smtp_password", None)
    return data


def validate_custom_smtp(form_data: Mapping[str, Any], *, password_saved: bool = False) -> list[tuple[str, str]]:
    """Validate the custom SMTP fields shared by the creation wizard and the form settings."""
    errors: list[tuple[str, str]] = []

    def text(name: str) -> str:
        return str(form_data.get(name) or "").strip()

    host = text("form_smtp_host")
    if not host:
        errors.append(("form_smtp_host", "Podaj adres serwera SMTP."))
    elif not SMTP_HOST_RE.fullmatch(host):
        errors.append(("form_smtp_host", "Adres serwera SMTP jest nieprawidłowy."))
    port = text("form_smtp_port")
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        errors.append(("form_smtp_port", "Port musi być liczbą od 1 do 65535."))
    timeout = text("form_smtp_timeout") or "10"
    if not timeout.isdigit() or not 1 <= int(timeout) <= 120:
        errors.append(("form_smtp_timeout", "Limit czasu musi być liczbą sekund od 1 do 120."))
    mail_from = text("form_smtp_mail_from")
    if not mail_from:
        errors.append(("form_smtp_mail_from", "Podaj adres nadawcy."))
    elif not EMAIL_REGEX.fullmatch(mail_from):
        errors.append(("form_smtp_mail_from", "Adres nadawcy jest nieprawidłowy."))
    reply_to = text("form_smtp_reply_to")
    if reply_to and not EMAIL_REGEX.fullmatch(reply_to):
        errors.append(("form_smtp_reply_to", "Adres do odpowiedzi jest nieprawidłowy."))
    for field in ("form_smtp_sender_name", "form_smtp_mail_from", "form_smtp_reply_to", "form_smtp_user", "form_smtp_host"):
        if re.search(r"[\r\n]", str(form_data.get(field) or "")):
            errors.append((field, "Pole nie może zawierać znaków nowej linii."))
    if len(text("form_smtp_sender_name")) > 255:
        errors.append(("form_smtp_sender_name", "Nazwa nadawcy może mieć najwyżej 255 znaków."))
    if form_data.get("form_smtp_use_tls") == "on" and form_data.get("form_smtp_use_ssl") == "on":
        errors.append(("form_smtp_use_ssl", "Wybierz STARTTLS albo SSL/TLS, nie oba naraz."))
    if text("form_smtp_user") and not str(form_data.get("form_smtp_password") or ""):
        clearing = form_data.get("form_smtp_clear_password") == "on"
        if clearing and password_saved:
            errors.append(("form_smtp_password", "Usuwasz hasło, ale konto ma nazwę użytkownika. "
                                                 "Podaj nowe hasło albo wyczyść nazwę użytkownika."))
        elif not password_saved:
            errors.append(("form_smtp_password", "Podaj hasło użytkownika SMTP."))
    return errors


class MailSettingsService:
    def __init__(self, secret_key: str) -> None:
        digest = hashlib.sha256(str(secret_key or "").encode("utf-8")).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(digest))
        self._fingerprint_key = hmac.new(digest, b"smtp-config-fingerprint", hashlib.sha256).digest()

    def encrypt_password(self, value: str) -> str | None:
        password = str(value or "")
        return self._fernet.encrypt(password.encode("utf-8")).decode("ascii") if password else None

    def decrypt_password(self, value: str | None) -> str:
        if not value:
            return ""
        try:
            return self._fernet.decrypt(value.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError, UnicodeError):
            return ""

    def update_form(self, form, form_data) -> None:
        """Save the delivery mode; the stored SMTP account changes only in the custom mode."""
        if "mail_mode" not in form_data:
            return
        form_data = mail_form_data(form_data)
        mode = str(form_data.get("mail_mode") or "system").strip()
        form.mail_mode = mode if mode in MAIL_MODES else "system"
        if form.mail_mode != "custom":
            return
        form.smtp_config = {
            **(form.smtp_config if isinstance(form.smtp_config, dict) else {}),
            **self.config_from_form(form_data, prefix="form_smtp_"),
        }
        password = str(form_data.get("form_smtp_password") or "")
        if password:
            form.smtp_password_encrypted = self.encrypt_password(password)
        elif form_data.get("form_smtp_clear_password") == "on":
            form.smtp_password_encrypted = None

    def form_settings_changed(self, form, form_data) -> bool:
        """Whether a submitted form would change the delivery mode, SMTP account or password."""
        if "mail_mode" not in form_data:
            return False
        form_data = mail_form_data(form_data)
        mode = str(form_data.get("mail_mode") or "system").strip()
        if mode != str(form.mail_mode or "system"):
            return True
        if mode != "custom":
            return False
        if form_data.get("form_smtp_password") or (
            form_data.get("form_smtp_clear_password") == "on" and form.smtp_password_encrypted
        ):
            return True

        def effective(config):
            public = self.public_config(config)
            security = smtp_security(public)
            return {**public, "use_tls": security == "starttls", "use_ssl": security == "ssl"}

        return effective(form.smtp_config) != effective(self.config_from_form(form_data, prefix="form_smtp_"))

    def config_fingerprint(self, db, form, app_config: Mapping[str, Any]) -> str:
        """Opaque keyed digest telling whether a recorded test still matches the live configuration."""
        mode = str(getattr(form, "mail_mode", "system") or "system")
        if mode == "custom":
            config, secret = form.smtp_config, form.smtp_password_encrypted
        else:
            settings = db.execute(select(SystemMailSettings).order_by(SystemMailSettings.id)).scalars().first()
            if settings and settings.smtp_config:
                config, secret = settings.smtp_config, settings.smtp_password_encrypted
            else:
                resolved = self.resolve_smtp(db, form, app_config) or {}
                config = {key: value for key, value in resolved.items() if key != "smtp_password"}
                return self._digest([mode, config, ""])
        return self._digest([mode, self.public_config(config), secret or ""])

    def _digest(self, value: Any) -> str:
        payload = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        return hmac.new(self._fingerprint_key, payload, hashlib.sha256).hexdigest()[:32]

    def get_or_create_system_settings(self, db) -> SystemMailSettings:
        settings = db.execute(select(SystemMailSettings).order_by(SystemMailSettings.id)).scalars().first()
        if settings is None:
            settings = SystemMailSettings(smtp_config={}, layout_config=dict(DEFAULT_LAYOUT))
            db.add(settings)
            db.flush()
        return settings

    def update_system(self, settings: SystemMailSettings, form_data, *, updated_by_user_id: int | None) -> None:
        settings.smtp_config = self.config_from_form(form_data, prefix="system_smtp_")
        password = str(form_data.get("system_smtp_password") or "")
        if password:
            settings.smtp_password_encrypted = self.encrypt_password(password)
        elif form_data.get("system_smtp_clear_password") == "on":
            settings.smtp_password_encrypted = None
        settings.layout_config = self.layout_from_form(form_data)
        settings.updated_by_user_id = updated_by_user_id

    def resolve_smtp(self, db, form, app_config: Mapping[str, Any]) -> dict[str, Any] | None:
        mode = str(getattr(form, "mail_mode", "system") or "system")
        if mode == "disabled":
            return None
        if mode == "custom":
            return self._resolved_config(
                getattr(form, "smtp_config", None),
                self.decrypt_password(getattr(form, "smtp_password_encrypted", None)),
            )
        settings = db.execute(select(SystemMailSettings).order_by(SystemMailSettings.id)).scalars().first()
        if settings and settings.smtp_config:
            return self._resolved_config(
                settings.smtp_config,
                self.decrypt_password(settings.smtp_password_encrypted),
            )
        legacy = {
            "host": app_config.get("SMTP_HOST", ""),
            "port": app_config.get("SMTP_PORT", 587),
            "user": app_config.get("SMTP_USER", ""),
            "mail_from": app_config.get("MAIL_FROM", ""),
            "sender_name": app_config.get("MAIL_SENDER_NAME", ""),
            "use_tls": app_config.get("SMTP_USE_TLS", True),
            "use_ssl": app_config.get("SMTP_USE_SSL", False),
            "timeout": app_config.get("SMTP_TIMEOUT", DEFAULT_SMTP_TIMEOUT),
            "reply_to": app_config.get("MAIL_REPLY_TO", ""),
        }
        return self._resolved_config(legacy, str(app_config.get("SMTP_PASSWORD") or ""))

    def get_layout(self, db) -> dict[str, Any]:
        settings = db.execute(select(SystemMailSettings).order_by(SystemMailSettings.id)).scalars().first()
        layout = dict(DEFAULT_LAYOUT)
        if settings and isinstance(settings.layout_config, dict):
            layout.update(settings.layout_config)
        if layout.get("logo_position") not in LOGO_POSITIONS:
            layout["logo_position"] = DEFAULT_LAYOUT["logo_position"]
        if layout.get("logo_alignment") not in LOGO_ALIGNMENTS:
            layout["logo_alignment"] = DEFAULT_LAYOUT["logo_alignment"]
        layout["logo_height_px"] = _bounded_int(
            layout.get("logo_height_px"), DEFAULT_LAYOUT["logo_height_px"], 16, 200
        )
        return layout

    def config_from_form(self, form_data, *, prefix: str) -> dict[str, Any]:
        return {
            "host": str(form_data.get(f"{prefix}host") or "").strip(),
            "port": _bounded_int(form_data.get(f"{prefix}port"), 587, 1, 65535),
            "user": str(form_data.get(f"{prefix}user") or "").strip(),
            "mail_from": str(form_data.get(f"{prefix}mail_from") or "").strip(),
            "sender_name": str(form_data.get(f"{prefix}sender_name") or "").strip(),
            "use_tls": form_data.get(f"{prefix}use_tls") == "on",
            "use_ssl": form_data.get(f"{prefix}use_ssl") == "on",
            "timeout": _bounded_int(form_data.get(f"{prefix}timeout"), DEFAULT_SMTP_TIMEOUT, 1, 120),
            "reply_to": str(form_data.get(f"{prefix}reply_to") or "").strip(),
        }

    def layout_from_form(self, form_data) -> dict[str, Any]:
        primary = _safe_color(form_data.get("layout_primary_color"), DEFAULT_LAYOUT["primary_color"])
        accent = _safe_color(form_data.get("layout_accent_color"), DEFAULT_LAYOUT["accent_color"])
        logo_id = str(form_data.get("layout_logo_id") or "").strip()
        logo_position = str(form_data.get("layout_logo_position") or DEFAULT_LAYOUT["logo_position"]).strip()
        logo_alignment = str(form_data.get("layout_logo_alignment") or DEFAULT_LAYOUT["logo_alignment"]).strip()
        return {
            "platform_name": str(form_data.get("layout_platform_name", "")).strip()[:255],
            "primary_color": primary,
            "accent_color": accent,
            "footer_html": sanitize_content_html(str(form_data.get("layout_footer_html") or "").strip())[:50_000],
            "logo_id": int(logo_id) if logo_id.isdigit() else None,
            "logo_position": logo_position if logo_position in LOGO_POSITIONS else DEFAULT_LAYOUT["logo_position"],
            "logo_alignment": logo_alignment if logo_alignment in LOGO_ALIGNMENTS else DEFAULT_LAYOUT["logo_alignment"],
            "logo_height_px": _bounded_int(
                form_data.get("layout_logo_height_px"), DEFAULT_LAYOUT["logo_height_px"], 16, 200
            ),
            "body_background": _safe_color(
                form_data.get("layout_body_background"),
                DEFAULT_LAYOUT["body_background"],
            ),
            "card_background": _safe_color(
                form_data.get("layout_card_background"),
                DEFAULT_LAYOUT["card_background"],
            ),
            "light_panel_background": _safe_color(
                form_data.get("layout_light_panel_background"),
                DEFAULT_LAYOUT["light_panel_background"],
            ),
                    }

    def test_connection(self, config: Mapping[str, Any]) -> None:
        host = str(config.get("smtp_host") or config.get("host") or "").strip()
        port = _bounded_int(config.get("smtp_port") or config.get("port"), 587, 1, 65535)
        timeout = _bounded_int(config.get("timeout"), DEFAULT_SMTP_TIMEOUT, 1, 120)
        if not host:
            raise ValueError("Podaj host SMTP.")
        smtp_class = smtplib.SMTP_SSL if config.get("use_ssl") else smtplib.SMTP
        with smtp_class(host, port, timeout=timeout) as smtp:
            smtp.ehlo()
            if config.get("use_tls") and not config.get("use_ssl"):
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            user = str(config.get("smtp_user") or config.get("user") or "").strip()
            password = str(config.get("smtp_password") or "")
            if user and password:
                smtp.login(user, password)

    @staticmethod
    def public_config(value: Mapping[str, Any] | None) -> dict[str, Any]:
        source = value if isinstance(value, Mapping) else {}
        return {
            "host": str(source.get("host") or ""),
            "port": _bounded_int(source.get("port"), 587, 1, 65535),
            "user": str(source.get("user") or ""),
            "mail_from": str(source.get("mail_from") or ""),
            "sender_name": str(source.get("sender_name") or ""),
            "use_tls": bool(source.get("use_tls")),
            "use_ssl": bool(source.get("use_ssl")),
            "timeout": _bounded_int(source.get("timeout"), DEFAULT_SMTP_TIMEOUT, 1, 120),
            "reply_to": str(source.get("reply_to") or ""),
        }

    @staticmethod
    def _resolved_config(value: Mapping[str, Any] | None, password: str) -> dict[str, Any] | None:
        config = MailSettingsService.public_config(value)
        if not config["host"] or not config["mail_from"]:
            return None
        return {
            "smtp_host": config["host"],
            "smtp_port": config["port"],
            "smtp_user": config["user"],
            "smtp_password": password,
            "mail_from": config["mail_from"],
            "sender_name": config["sender_name"],
            "use_tls": config["use_tls"],
            "use_ssl": config["use_ssl"],
            "timeout": config["timeout"],
            "reply_to": config["reply_to"],
        }


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return min(maximum, max(minimum, parsed))


def _safe_color(value: Any, fallback: str) -> str:
    candidate = str(value or "").strip()
    if len(candidate) == 7 and candidate.startswith("#") and all(char in "0123456789abcdefABCDEF" for char in candidate[1:]):
        return candidate
    return fallback
