"""Preview of an unsaved mail layout: the production renderer fed with synthetic data.

Nothing here writes to the database, sends mail or reads a submission.
"""
from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from models import Logo
from services.mail_template_service import render_platform_mail_html, render_template_text, sanitize_content_html
from services.system_mail_registry import SYSTEM_MAIL_BY_ID, load_default_template, system_mail_variables

# Reserved domain (RFC 2606): the address can never lead to a real process.
EXAMPLE_URL = "https://example.invalid/podglad"
SAMPLE_DETAILS = (("Numer zgłoszenia", "ZGŁ-2026-001"), ("Formularz", "Wniosek o szkolenie"), ("Data", "10.11.2026"))
SAMPLE_DOCUMENTS = {
    "document_received": ["Umowa.pdf"],
    "agreement_signed_by_office": ["Umowa-podpisana.pdf"],
}


def sample_mail_context(mail_type_id: str, template) -> dict[str, Any]:
    """Synthetic values of every variable available in the given system message."""
    context: dict[str, Any] = {variable.name: variable.example for variable in system_mail_variables(mail_type_id)}
    context.update(template.context_defaults)
    context.update(
        mail_details=list(SAMPLE_DETAILS),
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
               logo_url_builder: Callable[[Logo], str]) -> dict[str, str]:
        """Compose the message the same way as ``MailDispatchService`` does, without a submission."""
        if mail_type_id not in SYSTEM_MAIL_BY_ID:
            raise KeyError(mail_type_id)
        default = load_default_template(mail_type_id)
        template = self.dispatch_service.resolve_system_template(db, event_type=mail_type_id)
        context = sample_mail_context(mail_type_id, default)
        for key, value in context.items():
            if not value and (key.endswith("_url") or key.endswith("_link")):
                context[key] = EXAMPLE_URL
        for key, field in (("mail_action_text", "mail_action_text_template"),
                           ("mail_action_link_label", "mail_action_link_label_template")):
            if getattr(default, field, ""):
                context[key] = render_template_text(getattr(default, field), context)
        if mail_type_id in SAMPLE_DOCUMENTS:
            context["mail_documents"] = SAMPLE_DOCUMENTS[mail_type_id]

        layout = dict(layout)
        if layout.get("logo_id") and layout.get("logo_position") != "none":
            logo = db.get(Logo, layout["logo_id"])
            if logo and logo.active:
                layout["logo_url"] = logo_url_builder(logo)
        footer = self.global_footer(db)
        footer_html = ""
        if footer:
            layout["footer_html"] = ""
            footer_html = render_template_text(self.footer_html(footer, logo_url_builder), context, escape_html=True)
        html = render_platform_mail_html(template, context, footer_html=footer_html, layout=layout)
        return {
            "html": isolate_preview(html, image_source=logo_url_builder(SimpleNamespace(id=0, filename="logo"))),
            "subject": render_template_text(template.subject or "", context),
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
    policy = f"default-src 'none'; style-src 'unsafe-inline'; img-src {allowed}; form-action 'none'"
    html = re.sub(r"(?i)(<a\b[^>]*?)\s+target=(?:\"[^\"]*\"|'[^']*')", r"\1", html)
    head = f'<head>\n<meta http-equiv="Content-Security-Policy" content="{policy}">\n<base target="_blank">'
    return html.replace("<head>", head, 1)
