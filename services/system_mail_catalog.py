"""What the administrator sees about each platform message: category, real source, state, usage.

The source is described from the same rules as ``MailDispatchService.resolve_system_template``
and ``dispatch_submission_received``; nothing here changes which content is sent.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Mapping

from sqlalchemy import or_, select

from models import Form, MailTemplate, PlatformMailTemplate, PlatformMailTemplateVersion

from services.mail_template_validation import cached_default, cached_summary, variable_catalog
from services.system_mail_registry import SYSTEM_MAIL_TYPES, SystemMailTemplateError, SystemMailType

CATEGORIES = {
    "submission_received": "Zgłoszenia",
    "auto_rejected_by_condition": "Zgłoszenia",
    "returned_for_correction": "Zgłoszenia",
    "form_draft_resume": "Zgłoszenia",
    "new_submission_admin": "Powiadomienia administracyjne",
    "document_received": "Dokumenty",
    "stage_rollback": "Workflow",
    "agreement_signed_by_office": "Umowy",
    "agreement_rejected_by_office": "Umowy",
    "training_attendance_invitation": "Szkolenia",
    "training_survey_invitation": "Szkolenia",
}
CATEGORY_ORDER = ("Zgłoszenia", "Dokumenty", "Umowy", "Szkolenia", "Workflow", "Powiadomienia administracyjne")
# Who starts the event: the system on its own, or an administrator's decision in the panel.
ADMIN_ACTION = {"returned_for_correction", "stage_rollback", "agreement_signed_by_office",
                "agreement_rejected_by_office", "training_attendance_invitation", "training_survey_invitation"}
ADMIN_RECIPIENT = {"new_submission_admin", "document_received"}
POLICY_LABELS = {
    "platform_required": "Zawsze wiadomość platformy",
    "form_platform_fallback": "Formularz może mieć własną treść",
    "form_fallback": "Formularz może mieć własną treść",
    "dynamic": "Treść platformy uzupełniana przy zdarzeniu",
}
SOURCE_LABELS = {
    "default": "Szablon domyślny",
    "custom": "Szablon własny",
    "none": "Wymaga konfiguracji",
}
STATE_LABELS = {"ok": "Gotowa do wysyłki", "attention": "Wymaga uwagi", "blocked": "Nie jest wysyłana"}
SORTS = {
    "category": lambda item: (CATEGORY_ORDER.index(item["category"]), item["name"]),
    "name": lambda item: item["name"].lower(),
    "state": lambda item: ({"blocked": 0, "attention": 1, "ok": 2}[item["state"]], item["name"]),
    "modified": lambda item: item["modified_sort"],
}


@dataclass
class SourceInfo:
    source: str
    label: str
    state: str
    sendable: bool
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    content: Any = None
    default_error: str = ""


def describe_source(mail_type: SystemMailType, live: PlatformMailTemplate | None) -> SourceInfo:
    """Effective content of the platform message (form overrides are reported by ``usage``)."""
    try:
        default = cached_default(mail_type.id)
        default_error = ""
    except SystemMailTemplateError:
        default, default_error = None, "Pliki domyślne tej wiadomości są niekompletne lub nieczytelne."
    required = mail_type.source_policy == "platform_required"
    notes: list[str] = []
    if live is not None and (live.is_active or required):
        info = SourceInfo("custom", SOURCE_LABELS["custom"], "ok", True, content=live, default_error=default_error)
        if not live.is_active:
            # dispatch_submission_received skips an inactive template and does not fall back to the files.
            info.problems.append("Własny szablon jest wyłączony, a ta wiadomość nie może wtedy użyć treści domyślnej. "
                                 "Potwierdzenia nie są wysyłane.")
        if not (live.subject or "").strip():
            info.problems.append("Własny szablon ma pusty temat, więc wiadomość nie zostanie wysłana.")
        if info.problems:
            info.state, info.sendable = "blocked", False
        return info
    if live is not None:
        notes.append("Istnieje wyłączony własny szablon. Wysyłana jest treść domyślna.")
    if default is None:
        return SourceInfo("none", SOURCE_LABELS["none"], "blocked", False, [default_error], notes, None, default_error)
    return SourceInfo("default", SOURCE_LABELS["default"], "ok", True, [], notes, default, default_error)


def _form_override_query(mail_type: SystemMailType):
    conditions = [MailTemplate.template_type == mail_type.id]
    if mail_type.form_match == "type_or_trigger":
        conditions.append(MailTemplate.trigger_event == mail_type.id)
    if mail_type.form_trigger_status:
        conditions.append(MailTemplate.trigger_status == mail_type.form_trigger_status)
    return select(MailTemplate.form_id, MailTemplate.id, MailTemplate.name).where(
        MailTemplate.is_active.is_(True), MailTemplate.trigger_event != "workflow_stage", or_(*conditions))


def form_overrides(db, mail_type: SystemMailType) -> dict[int, list[tuple[int, str]]]:
    if mail_type.source_policy not in {"form_platform_fallback", "form_fallback"}:
        return {}
    found: dict[int, list[tuple[int, str]]] = {}
    for form_id, template_id, name in db.execute(_form_override_query(mail_type)):
        found.setdefault(form_id, []).append((template_id, name))
    return found


def usage(db, mail_type: SystemMailType) -> dict[str, Any]:
    """Forms that receive this platform message, and forms that replace it with their own template."""
    forms = db.execute(select(Form.id, Form.name, Form.is_active, Form.definition_json).order_by(Form.name)).all()
    overrides = form_overrides(db, mail_type)
    using, replaced, disabled = [], [], []
    for form_id, name, active, definition in forms:
        if not active:
            continue
        entry = {"id": form_id, "name": name}
        if isinstance(definition, Mapping) and definition.get("system_mail_disabled") is True:
            disabled.append(entry)
        elif form_id in overrides:
            replaced.append({**entry, "templates": [label for _, label in overrides[form_id]]})
        else:
            using.append(entry)
    return {
        "trigger": mail_type.trigger,
        "recipient": mail_type.recipient,
        "kind": "Akcja administratora" if mail_type.id in ADMIN_ACTION else "Automatycznie przy zdarzeniu",
        "using": using, "replaced": replaced, "disabled": disabled,
        "can_replace": mail_type.source_policy in {"form_platform_fallback", "form_fallback"},
    }


def readable(text: str, mail_type_id: str) -> str:
    """Subject for people: variables shown by their names, e.g. ``[Tytuł formularza]``."""
    labels = {item["name"]: item["label"] for item in variable_catalog(mail_type_id)}
    return re.sub(r"\{\{\s*([A-Za-z_]\w*)[^}]*\}\}", lambda match: f"[{labels.get(match.group(1), match.group(1))}]", text or "")


def catalog(db) -> list[dict[str, Any]]:
    """One row per registered message. Three queries in total, independent of the number of messages."""
    live = {row.template_type: row for row in db.execute(select(PlatformMailTemplate)).scalars()}
    drafts: dict[str, PlatformMailTemplateVersion] = {}
    actives: dict[str, PlatformMailTemplateVersion] = {}
    for version in db.execute(select(PlatformMailTemplateVersion).where(
            PlatformMailTemplateVersion.status.in_(("draft", "active")))).scalars():
        (drafts if version.status == "draft" else actives)[version.template_type] = version
    override_counts: dict[str, int] = {}
    overridden = db.execute(select(MailTemplate.form_id, MailTemplate.template_type, MailTemplate.trigger_event,
                                   MailTemplate.trigger_status).where(MailTemplate.is_active.is_(True),
                                                                      MailTemplate.trigger_event != "workflow_stage")).all()
    items = []
    for mail_type in SYSTEM_MAIL_TYPES:
        info = describe_source(mail_type, live.get(mail_type.id))
        if mail_type.source_policy in {"form_platform_fallback", "form_fallback"}:
            override_counts[mail_type.id] = len({form_id for form_id, kind, event, status in overridden if (
                kind == mail_type.id or (mail_type.form_match == "type_or_trigger" and event == mail_type.id)
                or (mail_type.form_trigger_status and status == mail_type.form_trigger_status))})
        validation = {"errors": 0, "warnings": 0, "ok": True, "issues": []}
        content = info.content
        if content is not None:
            validation = cached_summary(mail_type.id, subject=content.subject or "", html_body=content.html_body or "",
                                        text_body=content.text_body or "")
        state = info.state
        if state == "ok" and (validation["errors"] or info.default_error):
            state = "attention"
        modified = live[mail_type.id].updated_at if mail_type.id in live else None
        draft = drafts.get(mail_type.id)
        active = actives.get(mail_type.id)
        items.append({
            "id": mail_type.id, "name": mail_type.name, "type": mail_type,
            "category": CATEGORIES.get(mail_type.id, "Pozostałe"),
            "subject": readable(content.subject, mail_type.id) if content is not None else "",
            "trigger": mail_type.trigger, "recipient": mail_type.recipient,
            "recipient_kind": "admin" if mail_type.id in ADMIN_RECIPIENT else "participant",
            "recipient_label": "Administrator" if mail_type.id in ADMIN_RECIPIENT else "Uczestnik",
            "trigger_kind": "admin" if mail_type.id in ADMIN_ACTION else "automatic",
            "trigger_label": "Akcja administratora" if mail_type.id in ADMIN_ACTION else "Automatycznie",
            "policy": mail_type.source_policy, "policy_label": POLICY_LABELS[mail_type.source_policy],
            "source": info.source, "source_label": info.label, "problems": info.problems, "notes": info.notes,
            "state": state, "state_label": STATE_LABELS[state], "sendable": info.sendable,
            "validation": validation, "has_draft": draft is not None,
            "active_number": active.number if active else None,
            "modified": modified, "modified_sort": modified.isoformat() if modified else "",
            "form_overrides": override_counts.get(mail_type.id, 0),
        })
    return items


FILTERS = {
    "category": lambda item, value: item["category"] == value,
    "source": lambda item, value: item["source"] == value,
    "recipient": lambda item, value: item["recipient_kind"] == value,
    "trigger": lambda item, value: item["trigger_kind"] == value,
    "state": lambda item, value: item["state"] == value,
    "policy": lambda item, value: (value == "form" and item["policy"] in {"form_platform_fallback", "form_fallback"})
    or (value == "platform" and item["policy"] in {"platform_required", "dynamic"}),
    "validation": lambda item, value: (value == "errors" and item["validation"]["errors"] > 0)
    or (value == "warnings" and item["validation"]["warnings"] > 0 and not item["validation"]["errors"])
    or (value == "ok" and item["validation"]["ok"] and not item["validation"]["warnings"]),
    "draft": lambda item, value: item["has_draft"] == (value == "yes"),
}


def filter_items(items: list[dict[str, Any]], args: Mapping[str, str]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    applied = {key: str(args.get(key) or "").strip() for key in (*FILTERS, "q", "sort")}
    query = applied["q"].lower()
    result = []
    for item in items:
        haystack = " ".join((item["name"], item["subject"], item["id"], item["trigger"], item["category"],
                             item["recipient"], item["policy_label"])).lower()
        if query and query not in haystack:
            continue
        if all(FILTERS[key](item, value) for key, value in applied.items() if key in FILTERS and value):
            result.append(item)
    sort = applied["sort"] if applied["sort"] in SORTS else "category"
    applied["sort"] = sort
    result.sort(key=SORTS[sort], reverse=sort == "modified")
    return result, applied


def stats(items: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(items),
        "default": sum(item["source"] == "default" for item in items),
        "custom": sum(item["source"] == "custom" for item in items),
        "drafts": sum(item["has_draft"] for item in items),
        "attention": sum(item["state"] != "ok" for item in items),
    }
