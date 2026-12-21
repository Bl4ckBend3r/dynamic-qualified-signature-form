"""Szablony wiadomości jednego formularza jako lista do przeglądania: opis, wyzwalanie, stan, filtry.

Wszystko z jednego zapytania; reguły wyzwalania z ``WorkflowMailTriggerService``, bez dublowania.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

from sqlalchemy import select

from models import Form, MailTemplate
from services.system_mail_registry import FORM_MAIL_TEMPLATE_LABELS
from services.workflow_mail_trigger_service import WorkflowMailTriggerService

STATE_LABELS = {
    "active": "Włączony",
    "inactive": "Wyłączony",
    "needs_setup": "Wymaga konfiguracji",
}
SORTS = {"name": "Nazwa", "modified": "Ostatnia zmiana", "state": "Stan"}
FILTERS = {
    "state": {"": "Wszystkie", "active": "Włączone", "inactive": "Wyłączone", "needs_setup": "Wymagające konfiguracji"},
    "sending": {"": "Wszystkie", "automatic": "Wysyłane automatycznie", "manual": "Wysyłane ręcznie"},
}


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


def describe(template: MailTemplate, stages: list[dict], service: WorkflowMailTriggerService) -> dict[str, Any]:
    binding = service.binding_for_template(template, stages)
    stage = next((item for item in stages if item["value"] == binding["stage"]), None)
    decision = next((item for item in (stage or {}).get("decisions", []) if item["value"] == binding["decision"]), None)
    problems = []
    if binding["automatic"] and not stage:
        problems.append(binding["warning"] or "Wysyłka automatyczna nie ma wybranego etapu procesu.")
    if binding["automatic"] and not (template.subject or "").strip():
        problems.append("Brak tematu — wiadomość nie zostanie wysłana automatycznie.")
    if not _plain(template.content_html or template.html_body or "") and not (template.content_text or template.text_body or "").strip():
        problems.append("Brak treści.")
    if binding["automatic"] and stage:
        trigger = f"Automatycznie: etap „{stage['label']}”" + (f", decyzja „{decision['label']}”" if decision else "")
    elif binding["automatic"]:
        trigger = "Automatycznie (etap do wybrania)"
    else:
        trigger = "Ręcznie — wybierana przy wysyłce ze zgłoszenia"
    state = "needs_setup" if problems and template.is_active else ("active" if template.is_active else "inactive")
    return {
        "id": template.id,
        "name": template.name or "Bez nazwy",
        "description": template.content_title or _plain(template.content_html or "")[:120],
        "type_label": FORM_MAIL_TEMPLATE_LABELS.get(template.template_type, ""),
        "subject": template.subject or "",
        "trigger": trigger,
        "automatic": bool(binding["automatic"]),
        "recipient": "Uczestnik (adres ze zgłoszenia)",
        "state": state,
        "state_label": STATE_LABELS[state],
        "problems": problems,
        "is_active": bool(template.is_active),
        "modified": template.updated_at,
        "modified_sort": template.updated_at.isoformat() if template.updated_at else "",
    }


def catalog(db, form: Form) -> list[dict[str, Any]]:
    service = WorkflowMailTriggerService()
    stages = service.stage_options(form)
    templates = db.execute(select(MailTemplate).where(MailTemplate.form_id == form.id).order_by(MailTemplate.name)).scalars().all()
    return [describe(template, stages, service) for template in templates]


def filter_items(items: list[dict[str, Any]], args: Mapping[str, str]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    applied = {
        "q": str(args.get("q") or "").strip()[:100],
        "state": str(args.get("state") or ""),
        "sending": str(args.get("sending") or ""),
        "sort": str(args.get("sort") or "name"),
    }
    for key, options in FILTERS.items():
        if applied[key] not in options:
            applied[key] = ""
    if applied["sort"] not in SORTS:
        applied["sort"] = "name"
    needle = applied["q"].casefold()
    shown = [
        item for item in items
        if (not needle or needle in " ".join((item["name"], item["description"], item["subject"], item["trigger"])).casefold())
        and (not applied["state"] or item["state"] == applied["state"])
        and (not applied["sending"] or item["automatic"] == (applied["sending"] == "automatic"))
    ]
    if applied["sort"] == "modified":
        shown.sort(key=lambda item: item["modified_sort"], reverse=True)
    elif applied["sort"] == "state":
        order = {"needs_setup": 0, "active": 1, "inactive": 2}
        shown.sort(key=lambda item: (order[item["state"]], item["name"].casefold()))
    else:
        shown.sort(key=lambda item: item["name"].casefold())
    return shown, applied


def stats(items: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(items),
        "active": sum(item["state"] == "active" for item in items),
        "automatic": sum(item["automatic"] and item["is_active"] for item in items),
        "attention": sum(item["state"] == "needs_setup" for item in items),
    }
