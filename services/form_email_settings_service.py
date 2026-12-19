"""Read model and validation of the „E-mail” tab in the form settings.

Delivery mode and the SMTP account live on ``Form`` and work as soon as they are saved.
Notification settings live in the form definition, so a versioned form uses them after
publication. Nothing here sends mail; that stays in ``MailDispatchService``.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Mapping

from sqlalchemy import select

from form_loader import EMAIL_REGEX
from models import EmailLog
from services.admin_form_service import UNKNOWN_NOTIFICATION_STEP_MESSAGE
from services.mail_settings_service import MAIL_MODES, mail_form_data, smtp_security, validate_custom_smtp
from services.workflow_mail_trigger_service import WorkflowMailTriggerService
from validators.form_config_validator import (
    NOTIFICATION_RECIPIENT_INVALID,
    NOTIFICATION_RECIPIENT_REQUIRED,
    NOTIFICATION_UNKNOWN_STEP,
)


MODE_LABELS = {"system": "Poczta systemowa", "custom": "Własna poczta SMTP", "disabled": "Wyłączona wysyłka"}
SMTP_TEST_EVENT = "smtp_test"
RECIPIENT_FIELD = "new_submission_notification_email"
STEPS_FIELD = "document_notification_steps"
_FIELD_MESSAGES = {
    NOTIFICATION_RECIPIENT_REQUIRED: (RECIPIENT_FIELD, "Podaj adres e-mail odbiorcy albo wyłącz powiadomienia."),
    NOTIFICATION_RECIPIENT_INVALID: (RECIPIENT_FIELD, "Adres e-mail odbiorcy jest nieprawidłowy."),
    NOTIFICATION_UNKNOWN_STEP: (STEPS_FIELD, "Wybrano etap, którego nie ma już w workflow. Odznacz go i zapisz ponownie."),
    UNKNOWN_NOTIFICATION_STEP_MESSAGE: (
        STEPS_FIELD, "Wybrano etap, którego nie ma już w workflow. Odznacz go i zapisz ponownie."),
}


def _step_label(step: Mapping[str, Any]) -> str:
    return str(next((step[key] for key in ("admin_label", "user_label", "label", "name", "id") if step.get(key)), ""))


class FormEmailSettingsService:
    def __init__(self, mail_settings_service) -> None:
        self.mail_settings_service = mail_settings_service

    # Validation ------------------------------------------------------------
    def validate_delivery(self, form, form_data: Mapping[str, Any], *, tab_is_active: bool) -> dict[str, str]:
        """Errors of the delivery mode and SMTP account, keyed by field name.

        An unchanged, incomplete account must not block saving an unrelated tab.
        """
        if "mail_mode" not in form_data:
            return {}
        mode = str(form_data.get("mail_mode") or "system").strip()
        if mode not in MAIL_MODES:
            return {"mail_mode": "Wybierz sposób wysyłki wiadomości."}
        if mode != "custom":
            return {}
        if not tab_is_active and not self.mail_settings_service.form_settings_changed(form, form_data):
            return {}
        errors: dict[str, str] = {}
        for field, message in validate_custom_smtp(
            mail_form_data(form_data), password_saved=bool(form.smtp_password_encrypted)
        ):
            errors.setdefault("form_smtp_security" if field == "form_smtp_use_ssl" else field, message)
        return errors

    @staticmethod
    def field_errors(messages: list[str]) -> dict[str, str]:
        """Map shared definition errors to the fields of this tab."""
        errors: dict[str, str] = {}
        for message in messages:
            if message in _FIELD_MESSAGES:
                field, text = _FIELD_MESSAGES[message]
                errors.setdefault(field, text)
        return errors

    # Read model ------------------------------------------------------------
    def build_view(
        self,
        db,
        form,
        definition: Mapping[str, Any] | None,
        app_config: Mapping[str, Any],
        *,
        can_manage_system_mail: bool = False,
        form_data=None,
        errors: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Values for the template. ``form_data`` keeps rejected input, never the password."""
        definition = definition if isinstance(definition, Mapping) else {}
        saved_mode = str(form.mail_mode or "system")
        saved_mode = saved_mode if saved_mode in MAIL_MODES else "system"
        mode, smtp = saved_mode, self.mail_settings_service.public_config(form.smtp_config)
        if not form.smtp_config:
            smtp["use_tls"] = True
        notification = definition.get("new_submission_notification")
        notification = dict(notification) if isinstance(notification, Mapping) else {}
        system_enabled = definition.get("system_mail_disabled") is not True
        clear_password = False

        if form_data is not None and "mail_mode" in form_data:
            submitted = mail_form_data(form_data)
            posted_mode = str(form_data.get("mail_mode") or "")
            mode = posted_mode if posted_mode in MAIL_MODES else saved_mode
            if mode == "custom":
                smtp = self._rejected_smtp(submitted)
                clear_password = form_data.get("form_smtp_clear_password") == "on"
        if form_data is not None and form_data.get("new_submission_notification_present") == "1":
            system_enabled = (
                form_data.get("system_mail_enabled") == "on"
                if form_data.get("system_mail_enabled_present") == "1"
                else form_data.get("system_mail_disabled") != "on"
            )
            notification = {
                "enabled": form_data.get("new_submission_notification_enabled") == "on",
                "recipient_email": str(form_data.get(RECIPIENT_FIELD) or "").strip(),
                "document_notifications_enabled": form_data.get("document_notifications_enabled") == "on",
                "document_notification_steps": form_data.getlist(STEPS_FIELD) if hasattr(form_data, "getlist")
                else list(form_data.get(STEPS_FIELD) or []),
            }

        workflow = definition.get("workflow") if isinstance(definition.get("workflow"), Mapping) else {}
        selected = notification.get("document_notification_steps")
        selected = [str(item) for item in selected] if isinstance(selected, list) else []
        steps = [
            {"id": str(step["id"]), "label": _step_label(step), "selected": str(step["id"]) in selected,
             "active": step.get("active") is not False}
            for step in workflow.get("steps") or [] if isinstance(step, Mapping) and step.get("id")
        ]
        known = {step["id"] for step in steps}
        view = {
            "mode": mode,
            "mode_labels": MODE_LABELS,
            "smtp": smtp,
            "security": smtp_security(smtp),
            "password_saved": bool(form.smtp_password_encrypted),
            "clear_password": clear_password,
            "system_mail": self._system_mail(db, app_config, details=can_manage_system_mail),
            "system_enabled": system_enabled,
            "submissions_enabled": bool(notification.get("enabled")),
            "documents_enabled": bool(notification.get("document_notifications_enabled")),
            "recipient": str(notification.get("recipient_email") or ""),
            "steps": steps,
            "stale_steps": [item for item in dict.fromkeys(selected) if item not in known],
            "workflow": self._workflow_mail(form, definition, workflow),
            "errors": dict(errors or {}),
            "save_failed": form_data is not None,
        }
        view["issues"] = self._issues(view)
        view["last_test"] = self._last_test(db, form, app_config)
        view["status"] = self._status(view, unsaved=form_data is not None)
        return view

    def configuration_problem(self, db, form, app_config: Mapping[str, Any]) -> str:
        """Why the saved configuration cannot be tested at all; empty when it can."""
        if form.mail_mode == "disabled":
            return "Wysyłka jest wyłączona dla tego formularza. Włącz ją i zapisz zmiany, aby wykonać test."
        if self.mail_settings_service.resolve_smtp(db, form, app_config) is not None:
            return ""
        if form.mail_mode == "custom":
            return "Uzupełnij serwer SMTP i adres nadawcy, a potem zapisz zmiany."
        return "Poczta systemowa nie jest skonfigurowana. Zgłoś to administratorowi aplikacji."

    # Helpers ---------------------------------------------------------------
    @staticmethod
    def _rejected_smtp(data: Mapping[str, Any]) -> dict[str, Any]:
        values = {name: str(data.get(f"form_smtp_{name}") or "").strip()
                  for name in ("host", "port", "user", "mail_from", "sender_name", "timeout", "reply_to")}
        values["use_tls"] = data.get("form_smtp_use_tls") == "on"
        values["use_ssl"] = data.get("form_smtp_use_ssl") == "on"
        return values

    def _system_mail(self, db, app_config, *, details: bool) -> dict[str, Any]:
        config = self.mail_settings_service.resolve_smtp(db, SimpleNamespace(mail_mode="system"), app_config)
        view: dict[str, Any] = {"available": config is not None, "details": details}
        if config and details:
            view.update(host=config["smtp_host"], port=config["smtp_port"],
                        mail_from=config["mail_from"], security=smtp_security(config))
        return view

    @staticmethod
    def _workflow_mail(form, definition, workflow: Mapping[str, Any]) -> dict[str, Any]:
        triggers = WorkflowMailTriggerService()
        try:
            stages = triggers.stage_options(SimpleNamespace(definition_json=definition))
        except (TypeError, ValueError, AttributeError):
            stages = []  # An unfinished draft workflow must not hide the rest of the tab.
        bound, broken = set(), 0
        for template in form.mail_templates or []:
            if not template.is_active or str(template.trigger_event or "") != triggers.MARKER:
                continue
            binding = triggers.binding_for_template(template, stages)
            if binding["automatic"] and binding["stage"]:
                bound.add(binding["stage"])
            elif binding["warning"]:
                broken += 1
        notifications = [item for item in workflow.get("email_notifications") or [] if isinstance(item, Mapping)]
        return {
            "has_stages": bool(stages),
            "stages": len(bound),
            "broken": broken,
            "notifications": sum(1 for item in notifications if item.get("enabled")),
            "notifications_switch": bool(workflow.get("send_email_notifications")),
        }

    @staticmethod
    def _issues(view: Mapping[str, Any]) -> list[dict[str, str]]:
        """Active settings that cannot work yet. The tab script mirrors these rules."""
        issues: list[dict[str, str]] = []

        def add(target: str, message: str) -> None:
            issues.append({"target": target, "message": message})

        if view["mode"] == "disabled":
            return issues
        if view["mode"] == "system" and not view["system_mail"]["available"]:
            add("mail_mode", "Poczta systemowa nie jest skonfigurowana.")
        if view["mode"] == "custom":
            if not view["smtp"]["host"]:
                add("form_smtp_host", "Podaj adres serwera SMTP.")
            if not view["smtp"]["mail_from"]:
                add("form_smtp_mail_from", "Podaj adres nadawcy.")
        if view["system_enabled"] and (view["submissions_enabled"] or view["documents_enabled"]):
            if not EMAIL_REGEX.fullmatch(view["recipient"]):
                add(RECIPIENT_FIELD, "Podaj odbiorcę powiadomień administracyjnych.")
        if view["system_enabled"] and view["documents_enabled"]:
            if not any(step["selected"] for step in view["steps"]):
                add(STEPS_FIELD, "Wybierz etapy, dla których wysyłać powiadomienia o dokumentach.")
        return issues

    def _last_test(self, db, form, app_config) -> dict[str, Any] | None:
        row = db.execute(
            select(EmailLog.status, EmailLog.created_at, EmailLog.administrator_message, EmailLog.text_body)
            .where(EmailLog.form_id == form.id, EmailLog.event_type == SMTP_TEST_EVENT)
            .order_by(EmailLog.id.desc()).limit(1)
        ).first()
        if row is None:
            return None
        return {
            "ok": row.status == "sent",
            "at": row.created_at,
            "message": row.administrator_message or "",
            "current": bool(row.text_body)
            and row.text_body == self.mail_settings_service.config_fingerprint(db, form, app_config),
        }

    @staticmethod
    def _status(view: Mapping[str, Any], *, unsaved: bool) -> dict[str, str]:
        if view["mode"] == "disabled":
            return {"key": "disabled", "label": "Wysyłka wyłączona"}
        if view["issues"] or view["errors"]:
            return {"key": "incomplete", "label": "Wymaga uzupełnienia"}
        test = view["last_test"]
        if test and test["current"] and not unsaved:
            if test["ok"]:
                return {"key": "verified", "label": "Połączenie zweryfikowane"}
            return {"key": "failed", "label": "Błąd ostatniego testu"}
        return {"key": "configured", "label": "Skonfigurowano"}
