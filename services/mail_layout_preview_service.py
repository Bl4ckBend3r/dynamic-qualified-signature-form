"""Preview of an unsaved mail layout: the production renderer fed with synthetic data.

Nothing here writes to the database, sends mail or reads a submission.
"""
from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from markupsafe import Markup

from models import Logo
from services.mail_template_service import (
    quiet_missing_variables,
    html_to_text, render_platform_mail_html, render_platform_mail_text, render_template_text, sanitize_content_html,
)
from services.system_mail_registry import SYSTEM_MAIL_BY_ID, load_default_template, system_mail_variables

# Reserved domain (RFC 2606): the address can never lead to a real process.
EXAMPLE_URL = "https://example.invalid/podglad"
SAMPLE_DETAILS = (("Numer zgłoszenia", "ZGŁ-2026-001"), ("Formularz", "Wniosek o szkolenie"), ("Data", "10.11.2026"))
SAMPLE_DOCUMENTS = {
    "document_received": ["Umowa.pdf"],
    "agreement_signed_by_office": ["Umowa-podpisana.pdf"],
}


SCENARIOS = {
    "standard": "Standardowe dane",
    "minimal": "Brak danych opcjonalnych (warunki niespełnione)",
    "long": "Długie nazwy",
    "polish": "Polskie znaki",
    "many": "Wiele pozycji w tabelach",
}
LONG_VALUES = {
    "imie": "Maria-Magdalena", "imiona": "Maria-Magdalena Aleksandra", "nazwisko": "Konstantynopolitańczykiewicz-Brzęczyszczykiewicz",
    "form_name": "Wniosek o udział w szkoleniu podnoszącym kompetencje cyfrowe pracowników administracji samorządowej województwa",
}
POLISH_VALUES = {"imie": "Łucja", "imiona": "Łucja Żaneta", "nazwisko": "Gęślą-Jaźń", "form_name": "Zażółć gęślą jaźń — wniosek",
                 "session_name": "Ćwiczenia źródłowe", "survey_name": "Ocena szkolenia „Źdźbło”"}


def _rows_table(prefix: str, count: int) -> Markup:
    rows = "".join(f'<tr><td style="padding:4px 8px;border:1px solid #d0d7e2;">{prefix} {index}</td></tr>' for index in range(1, count + 1))
    return Markup(f'<table role="presentation" style="border-collapse:collapse;width:100%;">{rows}</table>')


def sample_mail_context(mail_type_id: str, template, *, scenario: str = "standard",
                        overrides: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Synthetic values of every variable available in the given system message.

    Links are never real: the preview fills them with an address on a reserved domain.
    """
    variables = system_mail_variables(mail_type_id)
    context: dict[str, Any] = {variable.name: variable.example for variable in variables}
    context.update(template.context_defaults)
    if scenario == "minimal":
        for variable in variables:
            if "jeśli" in variable.description or "gdy" in variable.description or variable.category in {"Linki", "Dokumenty", "Szkolenia"}:
                context[variable.name] = ""
    elif scenario == "long":
        context.update({key: value for key, value in LONG_VALUES.items() if key in context})
        context["form_title"] = context.get("form_name", "")
    elif scenario == "polish":
        context.update({key: value for key, value in POLISH_VALUES.items() if key in context})
    elif scenario == "many":
        for variable in variables:
            if variable.name.endswith("_table") or variable.name in {"available_trainings", "selected_trainings_list", "available_trainings_list"}:
                context[variable.name] = _rows_table("Pozycja", 12)
    for key, value in (overrides or {}).items():
        if key in context and not key.endswith(("_url", "_link")) and isinstance(value, str):
            context[key] = value[:200]
    context.update(
        mail_details=list(SAMPLE_DETAILS) if scenario != "minimal" else [],
        survey_description_lines=[context.get("survey_description", "")],
        session_name_lines=[context.get("session_name", "")],
        mail_message_lines=[],
    )
    return context


class MailLayoutPreviewService:
    def __init__(self, dispatch_service) -> None:
        self.dispatch_service = dispatch_service

    def global_footer(self, db):
        return self.dispatch_service.mail_footer_resolver.resolve(db, mail_type="global")

    def footer_html(self, footer, logo_url_builder: Callable[[Logo], str]) -> str:
        return self.dispatch_service.build_footer(footer, logo_url_builder=logo_url_builder)

    def footer_frame(self, footer, layout: Mapping[str, Any], logo_url_builder: Callable[[Logo], str]) -> str:
        """Standalone document with the current footer, or an empty text when no footer is used."""
        content = (self.footer_html(footer, logo_url_builder) if footer
                   else sanitize_content_html(str(layout.get("footer_html") or "")))
        if not content:
            return ""
        return isolate_preview(
            '<!doctype html><html lang="pl"><head></head><body style="margin:12px;font-family:Arial,sans-serif;'
            f'color:#1d2e5b;background:#ffffff;line-height:1.4;">{content}</body></html>',
            image_source=logo_url_builder(SimpleNamespace(id=0, filename="logo")))

    def render(self, db, *, mail_type_id: str, layout: Mapping[str, Any],
               logo_url_builder: Callable[[Logo], str], template=None, scenario: str = "standard",
               overrides: Mapping[str, str] | None = None) -> dict[str, str]:
        """Compose the message the same way as ``MailDispatchService`` does, without a submission.

        ``template`` is unsaved content from the editor; without it the content sent today is shown.
        Values deliberately missing in a scenario are not reported in the application log.
        """
        with quiet_missing_variables():
            return self._render(db, mail_type_id=mail_type_id, layout=layout, logo_url_builder=logo_url_builder,
                                template=template, scenario=scenario, overrides=overrides)

    def _render(self, db, *, mail_type_id: str, layout: Mapping[str, Any],
                logo_url_builder: Callable[[Logo], str], template=None, scenario: str = "standard",
                overrides: Mapping[str, str] | None = None) -> dict[str, str]:
        if mail_type_id not in SYSTEM_MAIL_BY_ID:
            raise KeyError(mail_type_id)
        default = load_default_template(mail_type_id)
        if template is None:
            template = self.dispatch_service.resolve_system_template(db, event_type=mail_type_id)
        context = sample_mail_context(mail_type_id, default, scenario=scenario, overrides=overrides)
        for key, value in context.items():
            if not value and (key.endswith("_url") or key.endswith("_link")) and scenario != "minimal":
                context[key] = EXAMPLE_URL
        for key, field in (("mail_action_text", "mail_action_text_template"),
                           ("mail_action_link_label", "mail_action_link_label_template")):
            if getattr(default, field, ""):
                context[key] = render_template_text(getattr(default, field), context)
        if mail_type_id in SAMPLE_DOCUMENTS:
            context["mail_documents"] = SAMPLE_DOCUMENTS[mail_type_id]

        return self.compose(db, template=template, context=context, layout=layout,
                            logo_url_builder=logo_url_builder, footer=self.global_footer(db))

    def render_form(self, db, *, form, template, context: dict[str, Any], layout: Mapping[str, Any],
                    logo_url_builder: Callable[[Logo], str], event_type: str = "form_template") -> dict[str, str]:
        """A form template as ``MailDispatchService`` sends it: platform layout and the footer chosen for the form."""
        footer = self.dispatch_service.mail_footer_resolver.resolve(db, mail_type=event_type, form=form, submission=None)
        with quiet_missing_variables():
            return self.compose(db, template=template, context=context, layout=layout,
                                logo_url_builder=logo_url_builder, footer=footer)

    def compose(self, db, *, template, context: dict[str, Any], layout: Mapping[str, Any],
                logo_url_builder: Callable[[Logo], str], footer=None) -> dict[str, str]:
        """Layout, footer, HTML and plain text the way dispatch builds them; HTML also isolated for the preview frame."""
        layout = dict(layout)
        if layout.get("logo_id") and layout.get("logo_position") != "none":
            logo = db.get(Logo, layout["logo_id"])
            if logo and logo.active:
                layout["logo_url"] = logo_url_builder(logo)
        footer_html = ""
        if footer:
            layout["footer_html"] = ""
            footer_html = render_template_text(self.footer_html(footer, logo_url_builder), context, escape_html=True)
        html = render_platform_mail_html(template, context, footer_html=footer_html, layout=layout)
        # Plain text exactly as MailDispatchService._render_submission_message builds it.
        layout_footer = render_template_text(str(layout.get("footer_html") or ""), context, escape_html=True)
        footer_text = html_to_text("\n".join(part for part in (layout_footer, footer_html) if part), preserve_links=True)
        platform_name = str(layout.get("platform_name") or "").strip()
        if platform_name:
            footer_text = "\n".join(part for part in (platform_name, footer_text) if part)
        return {
            "html": isolate_preview(html, image_source=logo_url_builder(SimpleNamespace(id=0, filename="logo"))),
            "source_html": html,
            "text": render_platform_mail_text(template, context, footer_text=footer_text),
            "subject": render_template_text(template.subject or "", context).replace("\r", " ").replace("\n", " "),
        }


def isolate_preview(html: str, *, image_source: str) -> str:
    """Add preview-only limits: images only from this application, links that open nothing.

    The frame has an empty ``sandbox`` attribute, so a link targeting a new window is refused by the browser.
    """
    parts = urlsplit(image_source)
    allowed = "'none'"
    if parts.scheme in {"http", "https"} and re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", parts.netloc):
        allowed = f"http://{parts.netloc} https://{parts.netloc}"
        # Relative addresses follow the address the editor was opened with, also behind a proxy.
        html = html.replace(f'src="{parts.scheme}://{parts.netloc}/', 'src="/')
        # Images inserted into a message point at the public address of the logo library; show them from this host.
        html = re.sub(r'src="https?://[A-Za-z0-9.\-:\[\]]+(/assets/logos/\d+/[\w.\-]+)"', r'src="\1"', html)
    policy = f"default-src 'none'; style-src 'unsafe-inline'; img-src {allowed}; form-action 'none'"
    html = re.sub(r"(?i)(<a\b[^>]*?)\s+target=(?:\"[^\"]*\"|'[^']*')", r"\1", html)
    head = f'<head>\n<meta http-equiv="Content-Security-Policy" content="{policy}">\n<base target="_blank">'
    return html.replace("<head>", head, 1)
