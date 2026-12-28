from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from html import escape
import logging
import mimetypes
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from flask import current_app, has_request_context, url_for
from sqlalchemy.exc import SQLAlchemyError

from services.access_token_service import participant_link_token, redact_tokens
from services.admin_mail_context_service import build_mail_context, mail_template_type_score
from services.footer_logo_service import (
    normalize_footer_logo_alignment,
    normalize_footer_logo_dimension,
    normalize_footer_logo_position,
)
from services.instruction_html_service import sanitize_instruction_html
from services.mail_footer_resolver import MailFooterResolver
from services.mail_recipient_service import MailRecipientResolver
from services.system_mail_registry import (
    CONFIRMATION_EVENTS,
    SYSTEM_MAIL_BY_ID,
    load_default_template,
)
from services.mail_template_service import html_to_text, render_platform_mail_html, render_platform_mail_text, render_template_text
from services.training_availability_service import TrainingAvailabilityService


logger = logging.getLogger(__name__)
NEW_SUBMISSION_ADMIN_EVENT = "new_submission_admin"
DOCUMENT_RECEIVED_ADMIN_EVENT = "document_received"


def _is_archived_submission(db, submission) -> bool:
    if submission is None:
        return False
    if getattr(submission, "deleted_at", None) is not None:
        return True
    submission_pk = getattr(submission, "id", None)
    if db is None or submission_pk is None:
        return False
    from models import FormSubmission
    from sqlalchemy import select

    deleted_at = db.execute(
        select(FormSubmission.deleted_at).where(FormSubmission.id == submission_pk)
        .execution_options(include_deleted_submissions=True)
    ).scalar_one_or_none()
    return deleted_at is not None


@dataclass(frozen=True)
class MailDispatchRequest:
    event_type: str
    recipient: str
    subject: str
    body: str
    context: dict[str, Any]


@dataclass(frozen=True)
class MailDispatchResult:
    status: str
    recipient: str = ""
    subject: str = ""
    error_message: str = ""
    log: Any | None = None
    deliveries: tuple = ()

    @property
    def sent(self) -> bool:
        return self.status == "sent"

    @property
    def skipped_by_policy(self) -> bool:
        return self.status == "skipped" and self.error_message == "SYSTEM_MAIL_DISABLED"


class MailDispatchService:
    """Central facade for rendering, sending and logging application e-mails."""

    def _disabled_system_mail_result(self, *, db, form, submission, event_type,
                                     recipient="", system_mail=False, definition=None):
        if not system_mail or event_type not in SYSTEM_MAIL_BY_ID or form is None:
            return None
        if definition is None:
            version = getattr(submission, "form_version", None)
            if getattr(submission, "form_version_id", None) and version is None:
                return None
            definition = (version.definition_json if version else getattr(form, "definition_json", {})) or {}
        if not isinstance(definition, dict) or definition.get("system_mail_disabled") is not True:
            return None
        reason = "SYSTEM_MAIL_DISABLED"
        log = self.log_email(db, form=form, submission=submission, to_email=str(recipient or ""),
                             status="skipped", event_type=event_type, error_message=reason)
        current_app.logger.info("mail_skipped reason=%s event=%s form_id=%s", reason, event_type, form.id)
        return MailDispatchResult("skipped", recipient=str(recipient or ""), error_message=reason, log=log)

    def __init__(
        self,
        *,
        notification_service=None,
        submission_repository=None,
        audit_log_service=None,
        smtp_sender=None,
        mail_settings_service=None,
        mail_footer_resolver=None,
    ) -> None:
        self.notification_service = notification_service
        self.submission_repository = submission_repository
        self.audit_log_service = audit_log_service
        self.smtp_sender = smtp_sender
        self.mail_settings_service = mail_settings_service
        self.mail_footer_resolver = mail_footer_resolver or MailFooterResolver()

    def dispatch_workflow_trigger_event(self, *, db, form, submission, event):
        """Send stage-entry and decision bindings for one persisted workflow event."""
        from sqlalchemy import select
        from models import EmailLog, MailTemplate
        from services.workflow_mail_trigger_service import WorkflowMailTriggerService

        version = submission.form_version
        if submission.form_version_id and version is None:
            current_app.logger.warning("mail_skipped reason=workflow_version_missing submission_id=%s event_id=%s", submission.id, event.id)
            return []
        definition = (version.definition_json if version else form.definition_json) or {}
        historical_form = SimpleNamespace(definition_json=definition)
        stages = WorkflowMailTriggerService().stage_options(historical_form)
        previous = str(event.previous_step or "")
        entered = str(event.new_step or "")
        decision = str(event.decision_code or "")
        results = []
        templates = db.execute(select(MailTemplate).where(
            MailTemplate.form_id == form.id,
            MailTemplate.trigger_event == WorkflowMailTriggerService.MARKER,
            MailTemplate.is_default_for_status.is_(True),
        )).scalars().all()
        for template in templates:
            stage_id = str(template.trigger_status or "")
            expected_decision = str(template.trigger_decision or "")
            stage = next((item for item in stages if item["value"] == stage_id), None)
            if not template.is_active or stage is None or (
                expected_decision and not any(d["value"] == expected_decision for d in stage["decisions"])
            ):
                current_app.logger.info("mail_skipped reason=inactive_or_unmapped_workflow_binding template_id=%s event_id=%s", template.id, event.id)
                continue
            matches = (previous == stage_id and decision == expected_decision) if expected_decision else (
                entered == stage_id and entered != previous
            )
            if not matches:
                current_app.logger.info("mail_skipped reason=workflow_event_mismatch template_id=%s event_id=%s", template.id, event.id)
                continue
            marker = f"workflow_event:{event.id}:template:{template.id}"
            existing = db.execute(select(EmailLog.id).where(
                EmailLog.submission_id == submission.id,
                EmailLog.template_id == template.id,
                EmailLog.administrator_message == marker,
            )).first()
            if existing:
                current_app.logger.info("mail_skipped reason=duplicate_workflow_event template_id=%s event_id=%s", template.id, event.id)
                continue
            result = self.dispatch_to_submission(
                db=db, form=form, submission=submission, template=template,
                to_email=submission.email, event_type="workflow_stage",
                event_id=marker, at_most_once_key=marker,
                extra_context={"workflow_step": stage_id, "decision_code": decision},
            )
            for delivery in result.deliveries or (result,):
                if delivery.log is not None:
                    delivery.log.administrator_message = marker
            results.append(result)
        return results

    def dispatch_workflow_decision_event(self, *, db, form, submission, decision, actor_id=None, group_config=None, step_config=None):
        """Consume a configured decision event; all automatic delivery stays here."""
        from sqlalchemy import select
        from models import EmailLog, SubmissionDecision

        definition = (submission.form_version.definition_json if submission.form_version else {}) or {}
        definition = (submission.form_version.definition_json if submission.form_version else {}) or {}
        workflow = definition.get("workflow") or {}
        item_event = decision is not None

        if workflow.get("flow_mode") == "explicit" and not item_event:
            if not workflow.get("send_email_notifications", False):
                return None

            decision_value = str(submission.officer_decision or "").strip().lower()

            notification_id = {
                "accepted": "application_accepted",
                "rejected": "application_rejected",
                "correction": "correction_required",
            }.get(decision_value)

            config = next(
                (
                    item
                    for item in workflow.get("email_notifications") or []
                    if isinstance(item, dict)
                    and item.get("id") == notification_id
                ),
                {},
            )

            enabled = bool(
                config.get("enabled", False)
                and config.get("automatic", False)
            )

        elif workflow.get("flow_mode") == "explicit":
            step = step_config or next(
                (
                    s
                    for s in workflow.get("steps", [])
                    if s.get("id") == decision.workflow_step
                ),
                {},
            )
            config = step.get("decision_email") or {}
            enabled = config.get("enabled", False)

        else:
            config = (group_config or {}).get("decision_email") or {}
            enabled = config.get("automatic", False)

        if not enabled:
            return None
        template_type = str(config.get("template_type") or "repeatable_item_decision")
        template = self.select_template(list(form.mail_templates), submission, template_type)
        participant = dict(decision.participant_snapshot_json or {}) if item_event else {}
        recipient = str(participant.get("email") or "") if item_event else str(submission.email or "")
        if item_event:
            already_sent = db.execute(select(EmailLog.id).where(
                EmailLog.item_decision_id == decision.id, EmailLog.to_email == recipient,
                EmailLog.template_id == getattr(template, "id", None), EmailLog.status == "sent",
                EmailLog.administrator_message.is_(None),
            )).scalars().first()
            if already_sent:
                return None
        context = {"participant": participant, "submission_id": submission.submission_id,
                   "form_name": submission.form_name,
                   "workflow_step": decision.workflow_step if item_event else (step_config or {}).get("id"),
                   "decision_code": decision.decision_code if item_event else submission.officer_decision,
                   "decision_label": decision.decision_label if item_event else submission.officer_decision,
                   "decision_comment": decision.comment if item_event else submission.officer_decision_reason}
        if item_event:
            context["decision_date"] = decision.decided_at
        else:
            decision_id = db.execute(select(SubmissionDecision.id).where(SubmissionDecision.submission_id == submission.id)
                .order_by(SubmissionDecision.id.desc())).scalars().first()
        result = self.dispatch_to_submission(db=db, form=form, submission=submission, template=template,
            to_email=recipient, event_type=template_type, sent_by_id=actor_id, extra_context=context,
            recipient_source=config.get("recipient_source"),
            event_id=f"item_decision:{decision.id}" if item_event else f"submission_decision:{decision_id}" if decision_id else "",
            at_most_once_key=f"item_decision:{decision.id}" if item_event else f"submission_decision:{decision_id}" if decision_id else "",
            record_uuid=decision.item_id if item_event else "", group_key=decision.group_key if item_event else "",
            participant_snapshot=participant if item_event else None, item_decision_id=decision.id if item_event else None)
        if item_event and result.log:
            result.log.repeatable_group_key = decision.group_key
            result.log.repeatable_item_id = decision.item_id
            result.log.item_decision_id = decision.id
        return result

    def render_template(self, template: str | None, context: dict[str, Any] | None = None) -> str:
        if not template:
            return ""
        return render_template_text(template, context or {})

    def render_subject(self, template: str | None, context: dict[str, Any] | None = None, fallback: str = "") -> str:
        return self.render_template(template or fallback, context)

    def render_body(self, template: str | None, context: dict[str, Any] | None = None, fallback: str = "") -> str:
        return self.render_template(template or fallback, context)

    def build_context_for_submission(
        self,
        form,
        submission=None,
        files: list | None = None,
        **builders,
    ) -> dict[str, Any]:
        builders.setdefault(
            "training_availability_service",
            TrainingAvailabilityService(self.submission_repository),
        )
        return build_mail_context(form, submission, files or [], **builders)

    def build_footer(self, footer=None, logo_url_builder=None, *, logo_url: str | None = None) -> str:
        if not footer:
            return ""
        alignment = normalize_footer_logo_alignment(getattr(footer, "logo_alignment", "left"))
        position = normalize_footer_logo_position(getattr(footer, "logo_position", "top"))
        width = normalize_footer_logo_dimension(getattr(footer, "logo_width", None), 20, 800)
        height = normalize_footer_logo_dimension(getattr(footer, "logo_height", None), 20, 400)

        logo = getattr(footer, "logo", None)
        logo_html = ""
        inline_logo_html = ""
        resolved_logo_url = logo_url if logo_url is not None else self._footer_logo_url(footer, logo_url_builder)
        if resolved_logo_url:
            image_width = width if width is not None else (None if height is not None else 160)
            image_styles = ["display:inline-block", "max-width:800px", "max-height:400px"]
            image_styles.append(f"width:{image_width}px" if image_width is not None else "width:auto")
            image_styles.append(f"height:{height}px" if height is not None else "height:auto")
            image_html = (
                f'<img src="{escape(resolved_logo_url, quote=True)}" '
                f'alt="{escape(str(getattr(logo, "name", "") or "Logo stopki"), quote=True)}" '
                f'style="{";".join(image_styles)};">'
            )
            logo_html = f'<div class="mail-footer-logo" style="text-align:{alignment};">{image_html}</div>'
            inline_logo_html = (
                f'<span class="mail-footer-logo" style="display:inline-block;text-align:{alignment};">'
                f"{image_html}</span>"
            )

        html_body = sanitize_instruction_html(getattr(footer, "html_body", "") or "")
        content_parts = []
        contact_html = sanitize_instruction_html(getattr(footer, "contact_html", "") or "")
        if contact_html:
            content_parts.append(f'<div class="mail-footer-contact">{contact_html}</div>')
        links = getattr(footer, "links", None) or []
        link_parts = []
        for item in links:
            if not isinstance(item, dict):
                continue
            label = escape(str(item.get("label") or ""))
            url = str(item.get("url") or "")
            if label and url.lower().startswith(("https://", "http://", "mailto:", "tel:")):
                link_parts.append(f'<a href="{escape(url, quote=True)}" rel="noopener noreferrer">{label}</a>')
        if link_parts:
            content_parts.append('<div class="mail-footer-links">' + " · ".join(link_parts) + "</div>")
        legal_text = sanitize_instruction_html(getattr(footer, "legal_text", "") or "")
        if legal_text:
            content_parts.append(f'<div class="mail-footer-legal">{legal_text}</div>')

        placeholder = "{{ footer_logo }}"
        if position == "inline":
            if placeholder in html_body:
                html_body = html_body.replace(placeholder, inline_logo_html)
                logo_html = ""
            elif logo_html:
                logger.warning(
                    "mail_footer_inline_logo_placeholder_missing footer_id=%s",
                    getattr(footer, "id", None),
                )
                position = "bottom"
        elif placeholder in html_body:
            html_body = html_body.replace(placeholder, "")
        if html_body:
            content_parts.insert(0, html_body)
        content_html = "\n".join(content_parts)

        if not logo_html:
            return content_html
        if position == "bottom":
            separator = "\n" if content_html else ""
            return content_html + separator + f'<div style="margin-top:16px;">{logo_html}</div>'
        if position in {"left", "right"}:
            padding = "0 16px 0 0" if position == "left" else "0 0 0 16px"
            logo_cell = f'<td style="vertical-align:top;padding:{padding};">{logo_html}</td>'
            content_cell = f'<td style="vertical-align:top;width:100%;">{content_html}</td>'
            cells = logo_cell + content_cell if position == "left" else content_cell + logo_cell
            return (
                '<table role="presentation" cellpadding="0" cellspacing="0" border="0" '
                f'style="width:100%;border-collapse:collapse;"><tr>{cells}</tr></table>'
            )
        separator = "\n" if content_html else ""
        return f'<div style="margin-bottom:16px;">{logo_html}</div>' + separator + content_html

    def _footer_for_submission(self, db, *, form, submission, event_type):
        version = getattr(submission, "form_version", None)
        if version is not None:
            snapshot = (version.definition_json or {}).get("mail_footer")
            return SimpleNamespace(**snapshot) if isinstance(snapshot, dict) else None
        return self.mail_footer_resolver.resolve(db, mail_type=event_type, form=form, submission=submission)

    def _render_submission_message(self, db, *, form, submission, template, context, event_type):
        from models import PlatformMailTemplate

        presentation = template
        if isinstance(template, PlatformMailTemplate) and event_type in SYSTEM_MAIL_BY_ID:
            # CTA wording belongs to the file default, including when the
            # administrator overrides the editable subject and message body.
            presentation = load_default_template(event_type)
        if getattr(presentation, "mail_action_text_template", "") or getattr(presentation, "mail_action_link_label_template", ""):
            context = dict(context)
            for key, field in (
                ("mail_action_text", "mail_action_text_template"),
                ("mail_action_link_label", "mail_action_link_label_template"),
            ):
                if key not in context and getattr(presentation, field, ""):
                    context[key] = render_template_text(getattr(presentation, field), context)
        if "mail_documents" not in context:
            document = (context.get("document_label") or context.get("signed_agreement_filename")
                        or context.get("signed_filename"))
            if document:
                context = {**context, "mail_documents": [str(document)]}
        footer = self._footer_for_submission(db, form=form, submission=submission, event_type=event_type)
        footer_logo_url, footer_images = self.footer_logo_for_email(db, footer)
        footer_html = render_template_text(
            self.build_footer(footer, logo_url=footer_logo_url), context, escape_html=True)
        layout = self._layout_for_db(db)
        if footer:
            layout = {**layout, "footer_html": ""}
        layout_footer = render_template_text(
            str(layout.get("footer_html") or ""), context, escape_html=True)
        footer_text = html_to_text("\n".join(part for part in (layout_footer, footer_html) if part), preserve_links=True)
        platform_name = str(layout.get("platform_name") or "").strip()
        if platform_name:
            footer_text = "\n".join(part for part in (platform_name, footer_text) if part)
        html_body = render_platform_mail_html(template, context, footer_html=footer_html, layout=layout)
        text_body = render_platform_mail_text(template, context, footer_text=footer_text)
        return html_body, text_body, footer, self._inline_images_from_layout(layout) + footer_images

    def dispatch_formatted_notice(self, *, db, form, submission, event_type, recipient,
                                  subject="", title="", message="", sent_by_id=None,
                                  action_text="", action_url="", action_link_label="",
                                  template_context=None):
        """Render a plain event notice through the same submission mail layout."""
        system_mail = event_type in SYSTEM_MAIL_BY_ID and sent_by_id is None
        skipped = self._disabled_system_mail_result(db=db, form=form, submission=submission,
            event_type=event_type, recipient=recipient, system_mail=system_mail)
        if skipped is not None:
            return skipped
        context = self.build_context_for_submission(form, submission, [])
        version = getattr(submission, "form_version", None)
        definition = (version.definition_json if version else {}) or {}
        event_at = datetime.now(timezone.utc).astimezone(ZoneInfo("Europe/Warsaw")).strftime("%d.%m.%Y, %H:%M:%S")
        context.update(
            form_name=str(definition.get("title") or form.title or form.name),
            mail_details=(("Numer zgłoszenia", submission.submission_id),
                          ("Formularz", str(definition.get("title") or form.title or form.name)),
                          ("Data", event_at)),
            mail_action_url=action_url,
        )
        if event_type in SYSTEM_MAIL_BY_ID:
            context.update(template_context or {})
            if action_text:
                context["mail_action_text"] = action_text
            if action_link_label:
                context["mail_action_link_label"] = action_link_label
            if message:
                context["mail_message"] = message
                context["mail_message_lines"] = message.split("\n")
            template = self.resolve_system_template(db, event_type=event_type, form=form)
            if title:
                template.content_title = title
            subject = self.render_subject(subject or template.subject, context)
        else:
            context.update(mail_action_text=action_text, mail_action_link_label=action_link_label)
            template = SimpleNamespace(
                content_title=title,
                html_body="<p>" + escape(message).replace("\n", "<br>") + "</p>",
                body_text=message,
            )
        html_body, text_body, footer, inline_images = self._render_submission_message(
            db, form=form, submission=submission, template=template, context=context,
            event_type=event_type)
        return self.dispatch_raw(
            db=db, form=form, submission=submission, event_type=event_type,
            recipient=recipient, subject=subject, html_body=html_body, text_body=text_body,
            footer=footer, inline_images=inline_images, sent_by_id=sent_by_id)

    @staticmethod
    def _footer_logo_url(footer, logo_url_builder=None) -> str:
        """Resolve a library logo for preview; mail delivery supplies a CID explicitly."""
        logo = getattr(footer, "logo", None)
        if logo_url_builder is None or logo is None or getattr(logo, "active", False) is False:
            return ""
        try:
            resolved = str(logo_url_builder(logo) or "").strip()
        except (TypeError, ValueError):
            return ""
        return resolved if resolved.lower().startswith(("https://", "http://", "cid:")) else ""

    @staticmethod
    def _footer_logo_dimension(value, minimum: int, maximum: int) -> int | None:
        return normalize_footer_logo_dimension(value, minimum, maximum)

    def select_template(self, templates: list[Any], submission=None, event_type: str | None = None):
        if not templates:
            return None
        if submission is None and not event_type:
            return templates[0]
        candidates = []
        for template in templates:
            if getattr(template, "is_active", True) is False:
                continue
            if getattr(template, "trigger_event", "") == "workflow_stage":
                continue
            if event_type and getattr(template, "trigger_event", "") and template.trigger_event != event_type:
                continue
            if submission is not None:
                if getattr(template, "trigger_status", "") and template.trigger_status != getattr(submission, "process_status", ""):
                    continue
                if getattr(template, "trigger_decision", "") and template.trigger_decision != getattr(submission, "officer_decision", ""):
                    continue
                type_score = self.mail_template_type_score(template, submission)
            else:
                type_score = 0
            if not any(
                [
                    getattr(template, "trigger_event", ""),
                    getattr(template, "trigger_status", ""),
                    getattr(template, "trigger_decision", ""),
                    getattr(template, "is_default_for_status", False),
                    type_score,
                ]
            ):
                continue
            score = 0
            score += 8 if event_type and getattr(template, "trigger_event", "") == event_type else 0
            score += 4 if submission is not None and getattr(template, "trigger_decision", "") == getattr(submission, "officer_decision", "") else 0
            score += 2 if submission is not None and getattr(template, "trigger_status", "") == getattr(submission, "process_status", "") else 0
            score += type_score
            score += 1 if getattr(template, "is_default_for_status", False) else 0
            candidates.append((score, getattr(template, "id", 0) or 0, template))
        if candidates:
            return sorted(candidates, key=lambda item: (item[0], item[1]), reverse=True)[0][2]
        return templates[0] if not event_type else None

    def resolve_system_template(self, db, *, event_type: str, form=None):
        """Apply the registered source priority, then read the file default."""
        from models import MailTemplate, PlatformMailTemplate
        from sqlalchemy import or_, select

        mail_type = SYSTEM_MAIL_BY_ID[event_type]
        policy = mail_type.source_policy
        if policy in {"form_platform_fallback", "form_fallback"} and form is not None:
            conditions = [MailTemplate.template_type == event_type]
            if mail_type.form_match == "type_or_trigger":
                conditions.append(MailTemplate.trigger_event == event_type)
            if mail_type.form_trigger_status:
                conditions.append(MailTemplate.trigger_status == mail_type.form_trigger_status)
            query = select(MailTemplate).where(
                MailTemplate.form_id == form.id,
                MailTemplate.is_active.is_(True),
                MailTemplate.trigger_event != "workflow_stage",
                or_(*conditions),
            )
            if mail_type.form_order == "default_then_latest":
                query = query.order_by(MailTemplate.is_default_for_status.desc(), MailTemplate.id.desc())
            else:
                query = query.order_by(MailTemplate.id.desc())
            template = db.execute(query).scalars().first()
            if template is not None:
                return template
        # Every registered type can have a global administrator override.  Form
        # templates still win where the type permits them.
        if policy in {"platform_required", "form_platform_fallback", "form_fallback", "dynamic"}:
            query = select(PlatformMailTemplate).where(PlatformMailTemplate.template_type == event_type)
            if policy != "platform_required":
                query = query.where(PlatformMailTemplate.is_active.is_(True))
            template = db.execute(query).scalar_one_or_none()
            if template is not None:
                return template
        return load_default_template(event_type)

    def mail_template_type_score(self, template, submission) -> int:
        return mail_template_type_score(template, submission)

    def dispatch(self, request: MailDispatchRequest, sender=None) -> bool:
        if not request.recipient or not request.subject or sender is None:
            return False
        try:
            sender(
                to=request.recipient,
                subject=request.subject,
                html_body=request.body,
                context=request.context,
                event_type=request.event_type,
            )
            return True
        except Exception:
            return False

    def dispatch_raw(
        self,
        *,
        event_type: str,
        recipient: str,
        subject: str,
        html_body: str,
        text_body: str = "",
        context: dict[str, Any] | None = None,
        sender=None,
        db=None,
        form=None,
        submission=None,
        template=None,
        footer=None,
        sent_by_id: int | None = None,
        attachments: list | None = None,
        inline_images: list[dict[str, Any]] | None = None,
        at_most_once_marker: str = "",
        repeatable_group_key: str = "",
        repeatable_item_id: str = "",
        retry_failed: bool = False,
        system_mail: bool = False,
    ) -> MailDispatchResult:
        if _is_archived_submission(db, submission):
            return MailDispatchResult("skipped", error_message="Zgłoszenie jest archiwalne.")
        skipped = self._disabled_system_mail_result(db=db, form=form, submission=submission,
            event_type=event_type, recipient=recipient, system_mail=system_mail)
        if skipped is not None:
            return skipped
        recipient = str(recipient or "").strip()
        subject = str(subject or "").strip()
        if not recipient:
            log = self.log_email(
                db,
                form=form,
                submission=submission,
                template=template,
                footer=footer,
                to_email=recipient,
                subject=subject,
                sent_by_id=sent_by_id,
                status="skipped",
                event_type=event_type,
                error_message="Brak odbiorcy.",
            )
            return MailDispatchResult("skipped", recipient, subject, "Brak odbiorcy.", log)
        if not subject:
            log = self.log_email(
                db,
                form=form,
                submission=submission,
                template=template,
                footer=footer,
                to_email=recipient,
                subject=subject,
                sent_by_id=sent_by_id,
                status="skipped",
                event_type=event_type,
                error_message="Brak tematu.",
            )
            return MailDispatchResult("skipped", recipient, subject, "Brak tematu.", log)
        sender = sender or self.smtp_sender or getattr(self.notification_service, "smtp_sender", None)
        if sender is None:
            log = self.log_email(
                db,
                form=form,
                submission=submission,
                template=template,
                footer=footer,
                to_email=recipient,
                subject=subject,
                sent_by_id=sent_by_id,
                status="skipped",
                event_type=event_type,
                error_message="Brak adaptera SMTP.",
            )
            return MailDispatchResult("skipped", recipient, subject, "Brak adaptera SMTP.", log)
        smtp_config = None
        if self.mail_settings_service and db is not None and form is not None:
            smtp_config = self.mail_settings_service.resolve_smtp(db, form, current_app.config)
        if smtp_config is None and not self.mail_settings_service:
            smtp_config = {
                "smtp_host": current_app.config.get("SMTP_HOST", ""),
                "smtp_port": current_app.config.get("SMTP_PORT", 587),
                "smtp_user": current_app.config.get("SMTP_USER", ""),
                "smtp_password": current_app.config.get("SMTP_PASSWORD", ""),
                "mail_from": current_app.config.get("MAIL_FROM", ""),
                "sender_name": current_app.config.get("MAIL_SENDER_NAME", ""),
                "reply_to": current_app.config.get("MAIL_REPLY_TO", ""),
                "use_tls": current_app.config.get("SMTP_USE_TLS", True),
                "use_ssl": current_app.config.get("SMTP_USE_SSL", False),
                "timeout": current_app.config.get("SMTP_TIMEOUT", 10),
            }
        if smtp_config is None:
            log = self.log_email(
                db, form=form, submission=submission, template=template, footer=footer,
                to_email=recipient, subject=subject, sent_by_id=sent_by_id,
                status="skipped", event_type=event_type, error_message="Brak konfiguracji SMTP.",
            )
            current_app.logger.warning("mail_skipped reason=smtp_not_configured form_id=%s", getattr(form, "id", None))
            return MailDispatchResult("skipped", recipient, subject, "Brak konfiguracji SMTP.", log)
        if at_most_once_marker:
            log = self._claim_at_most_once_delivery(
                db,
                form=form,
                submission=submission,
                template=template,
                footer=footer,
                recipient=recipient,
                subject=subject,
                sent_by_id=sent_by_id,
                event_type=event_type,
                html_body=html_body,
                text_body=text_body,
                marker=at_most_once_marker,
                repeatable_group_key=repeatable_group_key,
                repeatable_item_id=repeatable_item_id,
                retry_failed=retry_failed,
            )
            if log is None:
                return MailDispatchResult(
                    "skipped",
                    recipient,
                    subject,
                    "Wiadomość została już trwale zarejestrowana.",
                )
        else:
            log = self.log_email(
                db, form=form, submission=submission, template=template, footer=footer,
                to_email=recipient, subject=subject, sent_by_id=sent_by_id, status="pending",
                event_type=event_type, html_body=html_body, text_body=text_body,
            )
            if log is not None and callable(getattr(db, 'flush', None)):
                db.flush()
        try:
            sender(
                **smtp_config,
                to_emails=[recipient],
                subject=subject,
                html_body=html_body,
                text_body=text_body or html_body,
                inline_images=inline_images or [],
                attachments=attachments or [],
            )
            if log is not None:
                log.status = "sent"
            return MailDispatchResult("sent", recipient, subject, log=log)
        except Exception as exc:
            error_message = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            error_message = redact_tokens(submission, error_message)
            metrics = current_app.extensions.get("observability_metrics")
            if metrics is not None:
                metrics.operation_failures.labels(operation="mail_dispatch", kind="smtp").inc()
            current_app.logger.error(
                "mail_dispatch_failed error=%s", type(exc).__name__,
                extra={"event": "mail_dispatch_failed", "operation": "mail_dispatch", "form_id": getattr(form, "id", None)},
            )
            if log is not None:
                log.status = "failed"
                log.error_message = error_message
            return MailDispatchResult("failed", recipient, subject, error_message, log)

    def _claim_at_most_once_delivery(
        self,
        db,
        *,
        form,
        submission,
        template,
        footer,
        recipient: str,
        subject: str,
        sent_by_id: int | None,
        event_type: str,
        html_body: str,
        text_body: str,
        marker: str,
        repeatable_group_key: str = "",
        repeatable_item_id: str = "",
        retry_failed: bool = False,
    ):
        if db is None or submission is None or not getattr(submission, "id", None):
            raise RuntimeError("Trwały claim wiadomości wymaga zgłoszenia w bazie danych.")
        from models import EmailLog, FormSubmission
        from sqlalchemy import select

        db.execute(
            select(FormSubmission.id)
            .where(FormSubmission.id == submission.id)
            .with_for_update()
        ).scalar_one()
        existing = db.execute(
            select(EmailLog).where(
                EmailLog.submission_id == submission.id,
                EmailLog.event_type == event_type,
                EmailLog.to_email == recipient,
                EmailLog.administrator_message == marker,
                EmailLog.status.in_(("pending", "sent") if retry_failed or event_type == "agreement_signed_by_office"
                                    else ("pending", "sent", "failed")),
            )
        ).scalars().first()
        if existing is not None:
            db.rollback()
            return None
        log = self.log_email(
            db,
            form=form,
            submission=submission,
            template=template,
            footer=footer,
            to_email=recipient,
            subject=subject,
            sent_by_id=sent_by_id,
            status="pending",
            event_type=event_type,
            html_body=html_body,
            text_body=text_body,
        )
        if log is None:
            db.rollback()
            raise RuntimeError("Nie udało się utworzyć trwałego claimu wiadomości.")
        log.administrator_message = marker
        log.repeatable_group_key = repeatable_group_key or None
        log.repeatable_item_id = repeatable_item_id or None
        try:
            db.commit()
        except SQLAlchemyError:
            db.rollback()
            raise
        return log

    def dispatch_to_submission(
        self,
        *,
        db,
        form,
        submission,
        template=None,
        footer=None,
        to_email: str = "",
        subject_template: str = "",
        event_type: str = "manual",
        sent_by_id: int | None = None,
        files: list | None = None,
        context_builders: dict[str, Any] | None = None,
        extra_context: dict[str, Any] | None = None,
        logo_url_builder=None,
        attachments: list | None = None,
        recipient_source: dict | None = None,
        event_id: str = "",
        record_uuid: str = "",
        group_key: str = "",
        participant_snapshot: dict | None = None,
        item_decision_id: int | None = None,
        force_send: bool = False,
        at_most_once_key: str = "",
        use_configured_sources: bool = True,
        system_mail: bool = False,
        system_definition: dict | None = None,
    ) -> MailDispatchResult:
        if _is_archived_submission(db, submission):
            return MailDispatchResult("skipped", error_message="Zgłoszenie jest archiwalne.")
        skipped = self._disabled_system_mail_result(db=db, form=form, submission=submission,
            event_type=event_type, recipient=to_email or getattr(submission, "email", ""),
            system_mail=system_mail, definition=system_definition)
        if skipped is not None:
            return skipped
        if bool(record_uuid) != bool(group_key) or (participant_snapshot is not None and not record_uuid):
            return MailDispatchResult('failed', error_message='Zdarzenie osoby wymaga grupy i UUID odbiorcy.')
        version = getattr(submission, "form_version", None)
        definition = (version.definition_json if version else getattr(form, "definition_json", {})) or {}
        sources = [recipient_source] if recipient_source is not None else MailRecipientResolver.configured_sources(
            definition, event_type, template, step_id=str((extra_context or {}).get("workflow_step") or getattr(submission, "workflow_stage", "") or ""))
        if not use_configured_sources:
            sources = None
        if record_uuid and sources is None:
            sources = [{"type": "repeatable_group", "group": group_key}]
        if sources is not None:
            return self._dispatch_record_notifications(db=db, form=form, submission=submission, template=template,
                definition=definition, sources=sources, event_type=event_type, event_id=event_id,
                record_uuid=record_uuid, group_key=group_key, participant_snapshot=participant_snapshot,
                item_decision_id=item_decision_id, sent_by_id=sent_by_id, extra_context=extra_context,
                subject_template=subject_template, force_send=force_send,
                at_most_once_key=at_most_once_key, attachments=attachments)
        footer = self._footer_for_submission(db, form=form, submission=submission, event_type=event_type)
        if template is None or getattr(template, "is_active", True) is False:
            current_app.logger.warning("mail_skipped reason=template_missing_or_inactive event=%s", event_type)
            log = self.log_email(
                db,
                form=form,
                submission=submission,
                template=template,
                footer=footer,
                to_email=to_email or getattr(submission, "email", ""),
                sent_by_id=sent_by_id,
                status="skipped",
                event_type=event_type,
                error_message="Brak aktywnego szablonu maila.",
            )
            return MailDispatchResult(
                "skipped",
                recipient=to_email or getattr(submission, "email", ""),
                error_message="Brak aktywnego szablonu maila.",
                log=log,
            )
        context = self.build_context_for_submission(form, submission, files or [], **(context_builders or {}))
        context.update(extra_context or {})
        if getattr(template, "show_process_status", True) is False:
            context.update(
                process_status="",
                process_status_label="",
                current_stage="",
                current_stage_label="",
                status_label="",
            )
        subject = self.render_subject(subject_template or getattr(template, "subject", ""), context)
        html_body, text_body, footer, inline_images = self._render_submission_message(
            db, form=form, submission=submission, template=template, context=context, event_type=event_type)
        at_most_once_marker = ""
        if at_most_once_key:
            at_most_once_marker = json.dumps(
                {
                    "at_most_once_key": str(at_most_once_key),
                    "event_type": event_type,
                    "recipient": str(to_email or getattr(submission, "email", "")).strip(),
                },
                sort_keys=True,
            )
        return self.dispatch_raw(
            event_type=event_type,
            recipient=to_email or getattr(submission, "email", ""),
            subject=subject,
            html_body=html_body,
            text_body=text_body,
            context=context,
            db=db,
            form=form,
            submission=submission,
            template=template,
            footer=footer,
            sent_by_id=sent_by_id,
            inline_images=inline_images,
            attachments=attachments or [],
            at_most_once_marker=at_most_once_marker,
        )

    def dispatch_office_signed_agreement(self, *, db, form, submission, final_file, storage) -> MailDispatchResult:
        """Deliver one registered office agreement with its verified stored bytes attached."""
        from hashlib import sha256

        skipped = self._disabled_system_mail_result(db=db, form=form, submission=submission,
            event_type="agreement_signed_by_office", recipient=submission.email, system_mail=True)
        if skipped is not None:
            return skipped
        template = self.resolve_system_template(db, event_type="agreement_signed_by_office", form=form)
        try:
            content = storage.read_bytes(final_file.storage_path)
            if (len(content) != final_file.size_bytes
                    or sha256(content).hexdigest() != final_file.checksum_sha256):
                raise ValueError("Zapisany plik umowy nie odpowiada metadanym.")
        except Exception as exc:
            message = f"Nie udało się odczytać załącznika: {type(exc).__name__}"
            log = self.log_email(db, form=form, submission=submission, template=template,
                                 to_email=submission.email, status="failed",
                                 event_type="agreement_signed_by_office", error_message=message)
            return MailDispatchResult("failed", str(submission.email or ""), error_message=message, log=log)
        return self.dispatch_to_submission(
            db=db, form=form, submission=submission, template=template,
            to_email=submission.email, event_type="agreement_signed_by_office",
            attachments=[{"filename": final_file.filename, "content": content,
                          "content_type": "application/pdf"}],
            files=[{"filename": final_file.filename, "document_type": final_file.document_type,
                    "training_key": final_file.training_key, "signed": True}],
            extra_context={"signed_agreement_filename": final_file.filename,
                           "signed_agreements_text": final_file.filename},
            at_most_once_key=f"office-agreement-file:{final_file.id}",
            use_configured_sources=False,
            system_mail=True,
        )

    def dispatch_decision_email(self, submission_id: str, decision: str) -> MailDispatchResult:
        current_app.logger.info("mail_skipped reason=automatic_decision_email_disabled submission_id=%s", submission_id)
        return MailDispatchResult("skipped", error_message="Automatyczny mail decyzji jest wyłączony.")

    def dispatch_correction_accepted(self, submission_id: str) -> MailDispatchResult:
        """Send the configured, idempotent acceptance notification after correction."""
        database_url = str(current_app.config.get("DATABASE_URL") or "").strip()
        if not database_url:
            return MailDispatchResult("skipped", error_message="Brak bazy konfiguracji maili.")
        from database import create_session_factory
        from models import EmailLog, Form, FormSubmission, MailTemplate
        from sqlalchemy import or_, select

        with create_session_factory(database_url)() as db:
            submission = db.execute(
                select(FormSubmission).where(FormSubmission.submission_id == submission_id)
            ).scalar_one_or_none()
            if submission is None or not getattr(submission, "correction_completed_at", None):
                return MailDispatchResult("skipped", error_message="Zgłoszenie nie jest zaakceptowaną korektą.")
            form = db.execute(select(Form).where(Form.slug == submission.form_slug)).scalar_one_or_none()
            version = submission.form_version if getattr(submission, "form_version_id", None) else None
            form_definition = version.definition_json if version else getattr(form, "definition_json", {})
            workflow = ((form_definition or {}).get("workflow") or {}) if form else {}
            if form is None or not workflow.get("send_email_notifications"):
                return MailDispatchResult("skipped", error_message="Powiadomienia formularza są wyłączone.")
            duplicate = db.execute(
                select(EmailLog.id).where(
                    EmailLog.submission_id == submission.id,
                    EmailLog.event_type == "correction_accepted",
                    EmailLog.status.in_(("sent", "queued")),
                )
            ).first()
            template = db.execute(
                select(MailTemplate)
                .where(
                    MailTemplate.form_id == form.id,
                    MailTemplate.is_active.is_(True),
                    MailTemplate.trigger_event != "workflow_stage",
                    or_(MailTemplate.template_type == "correction_accepted", MailTemplate.trigger_event == "correction_accepted"),
                )
                .order_by(MailTemplate.id.desc())
            ).scalars().first()
            if template is None:
                return MailDispatchResult("skipped", error_message="Brak aktywnego szablonu correction_accepted.")
            sources = MailRecipientResolver.configured_sources(form_definition or {}, 'correction_accepted', template,
                step_id=submission.workflow_stage or submission.workflow_step)
            if sources is None:
                if not str(submission.email or '').strip():
                    return MailDispatchResult('skipped', error_message='Brak odbiorcy.')
                if duplicate:
                    return MailDispatchResult('skipped', error_message='Wiadomość dla tego zdarzenia została już wysłana.')
            result = self.dispatch_to_submission(
                db=db,
                form=form,
                submission=submission,
                template=template,
                event_type="correction_accepted",
                event_id=f"correction:{submission.correction_completed_at.isoformat()}",
                files=self.submission_repository.list_submission_files(submission_id),
            )
            self._commit_email_log(db)
            return result

    def dispatch_new_submission_notification(self, submission_id: str) -> MailDispatchResult:
        """Notify the configured administrator once for a completed initial submission."""
        database_url = str(current_app.config.get("DATABASE_URL") or "").strip()
        if not database_url:
            return MailDispatchResult("skipped", error_message="Brak bazy konfiguracji maili.")
        from database import create_session_factory
        from form_loader import EMAIL_REGEX
        from models import EmailLog, Form, FormSubmission
        from sqlalchemy import select

        with create_session_factory(database_url)() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            submission = db.execute(select(FormSubmission).where(
                FormSubmission.submission_id == submission_id).with_for_update()).scalar_one_or_none()
            if submission is None:
                return MailDispatchResult("skipped", error_message="Brak zgłoszenia.")
            definition = (submission.form_version.definition_json if submission.form_version else {}) or {}
            notification = definition.get("new_submission_notification") or {}
            if not isinstance(notification, dict) or notification.get("enabled") is not True:
                return MailDispatchResult("skipped", error_message="Powiadomienia wyłączone.")
            recipient = str(notification.get("recipient_email") or "").strip()
            if not EMAIL_REGEX.fullmatch(recipient):
                return MailDispatchResult("skipped", error_message="Niepoprawny adres odbiorcy.")
            form = db.execute(select(Form).where(Form.slug == submission.form_slug)).scalar_one_or_none()
            if form is None:
                return MailDispatchResult("skipped", error_message="Brak formularza.")
            skipped = self._disabled_system_mail_result(db=db, form=form, submission=submission,
                event_type=NEW_SUBMISSION_ADMIN_EVENT, recipient=recipient, system_mail=True)
            if skipped is not None:
                self._commit_email_log(db)
                return skipped
            already_recorded = db.execute(select(EmailLog.id).where(
                EmailLog.submission_id == submission.id,
                EmailLog.event_type == NEW_SUBMISSION_ADMIN_EVENT,
                EmailLog.status.in_(("pending", "sent", "failed")),
            )).first()
            if already_recorded:
                return MailDispatchResult("skipped", error_message="Powiadomienie zostało już zarejestrowane.")

            title = " ".join(str(definition.get("title") or form.title or form.name or form.slug).split())
            public_id = str(submission.submission_id)
            submitted_at = submission.created_at
            if isinstance(submitted_at, datetime):
                if submitted_at.tzinfo is None:
                    submitted_at = submitted_at.replace(tzinfo=timezone.utc)
                submitted_at = submitted_at.astimezone(ZoneInfo("Europe/Warsaw"))
                received = submitted_at.strftime("%d.%m.%Y, %H:%M:%S")
            else:
                received = str(submitted_at or "")
            context = {
                "form_name": title, "submission_id": public_id,
                "mail_details": (("Numer zgłoszenia", public_id), ("Formularz", title),
                                 ("Data wpływu", received)),
            }
            template = self.resolve_system_template(
                db, event_type=NEW_SUBMISSION_ADMIN_EVENT, form=form)
            html_body, text_body, footer, inline_images = self._render_submission_message(
                db, form=form, submission=submission, template=template, context=context,
                event_type=NEW_SUBMISSION_ADMIN_EVENT)
            result = self.dispatch_raw(
                event_type=NEW_SUBMISSION_ADMIN_EVENT, recipient=recipient,
                subject=self.render_subject(template.subject, context),
                html_body=html_body, text_body=text_body, db=db, form=form, submission=submission,
                footer=footer, inline_images=inline_images, system_mail=True,
            )
            self._commit_email_log(db)
            return result

    def dispatch_document_received_notification(
        self, submission_id: str, *, document_id: str, filename: str, checksum_sha256: str,
    ) -> MailDispatchResult:
        """Notify the configured office once for an accepted participant upload."""
        database_url = str(current_app.config.get("DATABASE_URL") or "").strip()
        if not database_url:
            return MailDispatchResult("skipped", error_message="Brak bazy konfiguracji maili.")
        from database import create_session_factory
        from form_loader import EMAIL_REGEX
        from models import EmailLog, Form, FormSubmission, SubmissionFile
        from sqlalchemy import select

        with create_session_factory(database_url)() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            submission = db.execute(select(FormSubmission).where(
                FormSubmission.submission_id == submission_id).with_for_update()).scalar_one_or_none()
            if submission is None or submission.form_version is None:
                return MailDispatchResult("skipped", error_message="Brak wersji zgłoszenia.")
            definition = submission.form_version.definition_json or {}
            notification = definition.get("new_submission_notification") or {}
            if not isinstance(notification, dict) or notification.get("document_notifications_enabled") is not True:
                return MailDispatchResult("skipped", error_message="Powiadomienia o dokumentach wyłączone.")
            recipient = str(notification.get("recipient_email") or "").strip()
            if not EMAIL_REGEX.fullmatch(recipient):
                return MailDispatchResult("skipped", error_message="Niepoprawny adres odbiorcy.")
            selected_steps = notification.get("document_notification_steps") or []
            if not isinstance(selected_steps, list) or not selected_steps:
                return MailDispatchResult("skipped", error_message="Nie wybrano etapów.")
            file = db.execute(select(SubmissionFile).where(
                SubmissionFile.submission_id == submission.id,
                SubmissionFile.document_id == document_id,
                SubmissionFile.filename == Path(filename).name,
                SubmissionFile.checksum_sha256 == checksum_sha256,
            ).order_by(SubmissionFile.id.desc()).limit(1)).scalar_one_or_none()
            if (file is None or file.uploaded_by_source != "participant"
                    or file.status not in {"uploaded", "signed"} and file.signature_status != "pending_review"
                    or file.generated_at is not None):
                return MailDispatchResult("skipped", error_message="Brak przyjętego uploadu uczestnika.")
            workflow = definition.get("workflow") or {}
            steps = [step for step in workflow.get("steps") or [] if isinstance(step, dict)]
            matching = next((step for step in steps if step.get("id") == file.workflow_step_at_upload), None)
            if matching is None:
                documents = [item for item in definition.get("documents") or [] if isinstance(item, dict)]
                configured = next((item for item in documents if item.get("id") == document_id), None)
                assigned_step = str((configured or {}).get("workflow_step") or "")
                matching = next((step for step in steps if step.get("id") == assigned_step), None)
            if matching is None:
                matching = next((step for step in steps if step.get("document_id") == document_id), None)
            if matching is None or matching.get("id") not in selected_steps:
                return MailDispatchResult("skipped", error_message="Etap nie jest objęty powiadomieniami.")
            event_fingerprint = sha256(json.dumps([
                submission.id, file.document_id, file.training_key, file.filename,
                file.checksum_sha256,
            ], ensure_ascii=False).encode("utf-8")).hexdigest()
            event_id = f"file:{event_fingerprint}"
            already_recorded = db.execute(select(EmailLog.id).where(
                EmailLog.submission_id == submission.id,
                EmailLog.event_type == DOCUMENT_RECEIVED_ADMIN_EVENT,
                EmailLog.administrator_message == event_id,
                EmailLog.status.in_(("pending", "sent", "failed")),
            )).first()
            if already_recorded:
                return MailDispatchResult("skipped", error_message="Powiadomienie zostało już zarejestrowane.")
            form = db.execute(select(Form).where(Form.slug == submission.form_slug)).scalar_one_or_none()
            if form is None or submission.form_version.form_id != form.id:
                return MailDispatchResult("skipped", error_message="Brak formularza.")
            skipped = self._disabled_system_mail_result(db=db, form=form, submission=submission,
                event_type=DOCUMENT_RECEIVED_ADMIN_EVENT, recipient=recipient, system_mail=True)
            if skipped is not None:
                self._commit_email_log(db)
                return skipped
            title = " ".join(str(definition.get("title") or form.title or form.name or form.slug).split())
            step_label = str(next((matching.get(key) for key in
                ("admin_label", "user_label", "label", "name", "id") if matching.get(key)), ""))
            configured_document = next((item for item in definition.get("documents") or []
                if isinstance(item, dict) and item.get("id") == document_id), {})
            document_label = str(next((configured_document.get(key) for key in
                ("participant_label", "label", "name", "id") if configured_document.get(key)), document_id))
            received_at = file.signed_at or file.updated_at or file.created_at
            if isinstance(received_at, datetime):
                if received_at.tzinfo is None:
                    received_at = received_at.replace(tzinfo=timezone.utc)
                received = received_at.astimezone(ZoneInfo("Europe/Warsaw")).strftime("%d.%m.%Y, %H:%M:%S")
            else:
                received = ""
            context = {
                "form_name": title, "submission_id": submission.submission_id,
                "mail_details": (("Numer zgłoszenia", submission.submission_id), ("Formularz", title),
                                 ("Dokument", document_label),
                                 ("Data wpływu", received)),
                "mail_documents": [document_label],
            }
            if has_request_context():
                admin_url = url_for("admin.submission_detail", form_id=form.id,
                                    submission_pk=submission.id, _external=True)
                context["mail_action_url"] = admin_url
            template = self.resolve_system_template(
                db, event_type=DOCUMENT_RECEIVED_ADMIN_EVENT, form=form)
            html_body, text_body, footer, inline_images = self._render_submission_message(
                db, form=form, submission=submission, template=template, context=context,
                event_type=DOCUMENT_RECEIVED_ADMIN_EVENT)
            result = self.dispatch_raw(
                event_type=DOCUMENT_RECEIVED_ADMIN_EVENT, recipient=recipient,
                subject=self.render_subject(template.subject, context), html_body=html_body,
                text_body=text_body, db=db, form=form, submission=submission,
                footer=footer, inline_images=inline_images, system_mail=True,
            )
            if result.log is not None:
                result.log.administrator_message = event_id
            self._commit_email_log(db)
            return result

    def dispatch_submission_received(
        self,
        submission_id: str,
        *,
        operation_id: str = "",
    ) -> MailDispatchResult:
        database_url = str(current_app.config.get("DATABASE_URL") or "").strip()
        if not database_url:
            return MailDispatchResult("skipped", error_message="Brak bazy konfiguracji maili.")
        from database import create_session_factory
        from models import Form, FormSubmission
        from sqlalchemy import select

        with create_session_factory(database_url)() as db:
            if operation_id and db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            submission = db.execute(
                select(FormSubmission).where(FormSubmission.submission_id == submission_id)
            ).scalar_one_or_none()
            if submission is None:
                return MailDispatchResult("skipped", error_message="Brak zgłoszenia.")
            form = db.execute(select(Form).where(Form.slug == submission.form_slug)).scalar_one_or_none()
            skipped = self._disabled_system_mail_result(db=db, form=form, submission=submission,
                event_type="submission_received", recipient=submission.email, system_mail=True)
            if skipped is not None:
                self._commit_email_log(db)
                return skipped
            template = self.resolve_system_template(db, event_type="submission_received")
            if form is None or template is None or not template.is_active:
                current_app.logger.warning("mail_skipped reason=submission_template_missing_or_inactive form_slug=%s", submission.form_slug)
                log = self.log_email(
                    db,
                    form=form,
                    submission=submission,
                    to_email=str(submission.email or ""),
                    status="skipped",
                    error_message="Brak aktywnego szablonu submission_received.",
                )
                self._commit_email_log(db)
                return MailDispatchResult(
                    "skipped",
                    recipient=str(submission.email or ""),
                    error_message="Brak aktywnego szablonu submission_received.",
                    log=log,
                )
            definition = (submission.form_version.definition_json if submission.form_version else form.definition_json) or {}
            for event in CONFIRMATION_EVENTS:
                sources = MailRecipientResolver.configured_sources(definition, event, template, step_id=submission.workflow_stage or submission.workflow_step)
                if sources is not None:
                    return self._dispatch_record_notifications(db=db, form=form, submission=submission, template=template,
                        definition=definition, sources=sources, event_type=event,
                        event_id=operation_id or 'submission_created',
                        at_most_once_key=operation_id, system_mail=True)
            if any(isinstance(field, dict) and field.get("type") == "repeatable_group"
                   and (field.get("submission_confirmation") or {}).get("enabled")
                   for field in definition.get("fields") or []):
                return self._dispatch_repeatable_confirmations(
                    db,
                    form,
                    submission,
                    template,
                    definition,
                    event_id=operation_id or "submission_created",
                    at_most_once_key=operation_id,
                )
            if not str(submission.email or "").strip():
                log = self.log_email(
                    db,
                    form=form,
                    submission=submission,
                    status="skipped",
                    error_message="Brak odbiorcy.",
                )
                self._commit_email_log(db)
                return MailDispatchResult("skipped", error_message="Brak odbiorcy.", log=log)
            context = self.build_context_for_submission(
                form,
                submission,
                [],
                platform_url=url_for("public_forms.index", _external=True),
            )
            subject = self.render_subject(template.subject, context)
            html_body, text_body, footer, inline_images = self._render_submission_message(
                db, form=form, submission=submission, template=template, context=context,
                event_type="submission_received")
            result = self.dispatch_raw(
                event_type="submission_received",
                recipient=submission.email,
                subject=subject,
                html_body=html_body,
                text_body=text_body,
                context=context,
                db=db,
                form=form,
                submission=submission,
                template=None,
                footer=footer,
                inline_images=inline_images,
                at_most_once_marker=(
                    json.dumps(
                        {
                            "at_most_once_key": operation_id,
                            "event_type": "submission_received",
                            "recipient": str(submission.email or "").strip(),
                        },
                        sort_keys=True,
                    )
                    if operation_id
                    else ""
                ),
                system_mail=True,
            )
            self._commit_email_log(db)
            return result

    def dispatch_form_draft_resume(self, draft_public_id: str, resume_url: str) -> MailDispatchResult:
        """Send a resumable-draft link without persisting its bearer token in EmailLog."""
        database_url = str(current_app.config.get("DATABASE_URL") or "").strip()
        if not database_url:
            return MailDispatchResult("skipped", error_message="Brak bazy konfiguracji maili.")
        from database import create_session_factory
        from models import Form, FormDraft
        from sqlalchemy import select

        with create_session_factory(database_url)() as db:
            draft = db.execute(select(FormDraft).where(FormDraft.public_id == draft_public_id)).scalar_one_or_none()
            if draft is None or draft.status != "active":
                return MailDispatchResult("skipped", error_message="Brak aktywnej wersji roboczej.")
            form = db.get(Form, draft.form_id)
            if form is None:
                return MailDispatchResult("skipped", error_message="Brak formularza.")
            skipped = self._disabled_system_mail_result(db=db, form=form, submission=None,
                event_type="form_draft_resume", recipient=draft.email, system_mail=True,
                definition=(draft.form_version.definition_json if draft.form_version else form.definition_json))
            if skipped is not None:
                self._commit_email_log(db)
                return skipped
            template = self.resolve_system_template(db, event_type="form_draft_resume", form=form)
            result = self.dispatch_to_submission(
                db=db,
                form=form,
                submission=None,
                template=template,
                to_email=draft.email,
                event_type="form_draft_resume",
                system_mail=True,
                system_definition=(draft.form_version.definition_json if draft.form_version else form.definition_json),
                extra_context={
                    "draft_resume_url": resume_url,
                    "draft_expires_at": draft.expires_at.isoformat(),
                    "form_title": form.title or form.name,
                },
            )
            if result.log is not None:
                result.log.html_body = "[redacted: resumable draft link]"
                result.log.text_body = "[redacted: resumable draft link]"
            self._commit_email_log(db)
            return result

    def _dispatch_repeatable_confirmations(
        self,
        db,
        form,
        submission,
        template,
        definition,
        *,
        event_id: str = "submission_created",
        at_most_once_key: str = "",
    ) -> MailDispatchResult:
        sources = [{"type": "repeatable_group", "group": field["name"],
                    "email_field": field["submission_confirmation"].get("email_field")}
                   for field in definition.get("fields", []) if field.get("type") == "repeatable_group"
                   and (field.get("submission_confirmation") or {}).get("enabled")]
        return self._dispatch_record_notifications(db=db, form=form, submission=submission, template=template,
            definition=definition, sources=sources, event_type="submission_created", event_id=event_id,
            legacy_confirmation=True, at_most_once_key=at_most_once_key)

    def _record_mail_context(self, recipient, submission, form, definition, extra_context):
        from services.public_submission_status_service import build_readonly_submission_status
        person = dict(recipient.participant)
        status = build_readonly_submission_status({
            'process_status': submission.process_status, 'workflow_stage': submission.workflow_stage,
            'workflow_step': submission.workflow_step, 'document_states': submission.document_states,
        }, form_config=definition)['status_label']
        context = self.build_context_for_submission(form, submission, participant=person,
            can_access_submission=recipient.can_access_submission, definition=definition)
        context.update({
            'form_title': form.title or form.name,
            'current_status': status, 'status_label': status, 'process_status_label': status,
            'platform_url': url_for('public_forms.index', _external=True),
        })
        # Event metadata is explicit. Never merge the submission or arbitrary extra_context.
        allowed = {'workflow_step', 'decision_code', 'decision_label', 'decision_comment', 'decision_date',
                   'document_id', 'document_label', 'document_type', 'action_label', 'step_label',
                   'due_at', 'overdue_by', 'overdue_hours', 'trigger_event'}
        context.update({key: value for key, value in (extra_context or {}).items() if key in allowed and not isinstance(value, (dict, list, tuple))})
        if not recipient.can_access_submission:
            context = {key: redact_tokens(submission, value) for key, value in context.items()}
            context['participant'] = {key: redact_tokens(submission, value) for key, value in person.items()}
        return context

    def _dispatch_record_notifications(self, *, db, form, submission, template, definition, sources,
            event_type, event_id='', record_uuid='', group_key='', participant_snapshot=None,
            item_decision_id=None, sent_by_id=None, extra_context=None, subject_template='',
            force_send=False, legacy_confirmation=False, at_most_once_key='', attachments=None,
            system_mail=False):
        from sqlalchemy import or_, select
        from models import EmailLog, FormSubmission, MailTemplate
        from form_loader import EMAIL_REGEX

        skipped = self._disabled_system_mail_result(db=db, form=form, submission=submission,
            event_type=event_type, recipient=getattr(submission, "email", ""),
            system_mail=system_mail, definition=definition)
        if skipped is not None:
            self._commit_email_log(db)
            return skipped

        if template is None or getattr(template, 'is_active', True) is False:
            return MailDispatchResult('skipped', error_message='Brak aktywnego szablonu maila.')
        if bool(record_uuid) != bool(group_key):
            return MailDispatchResult('failed', error_message='Zdarzenie osoby wymaga grupy i UUID.')
        try:
            recipients = MailRecipientResolver().resolve(submission, definition, sources,
                people_service=current_app.extensions['services'].decision_definition_service,
                record_uuid=record_uuid, group_key=group_key, participant_snapshot=participant_snapshot)
        except ValueError as exc:
            return MailDispatchResult('failed', error_message=str(exc))
        if attachments and any(not recipient.can_access_submission for recipient in recipients):
            return MailDispatchResult('failed', error_message='Odbiorca nie ma dostępu do załączników zgłoszenia.')
        template_kind = 'form' if isinstance(template, MailTemplate) else 'platform'
        template_content = {field: getattr(template, field, '') for field in (
            'name', 'subject', 'html_body', 'text_body', 'body_html', 'body_text', 'content_html', 'content_text', 'content_title',
            'content_intro', 'instruction_html', 'instruction_text', 'footer_note', 'show_process_status',
            'include_submission_details', 'use_platform_layout', 'mail_type')}
        frozen_template = SimpleNamespace(**template_content)
        template_revision = sha256(json.dumps(template_content, sort_keys=True, default=str).encode()).hexdigest()
        template_key = f'{template_kind}:{getattr(template, "id", "fallback")}:{template_revision}'
        occurrence = str(event_id or f'{submission.workflow_stage or submission.workflow_step}:{submission.process_status}')
        submission_pk = submission.id
        results = []
        # Persist the domain event before SMTP; each attempt then commits independently.
        # SMTP acceptance followed by a process crash before commit remains inherently ambiguous.
        db.commit()
        for recipient in recipients:
            if db.get_bind().dialect.name == 'sqlite':
                db.connection().exec_driver_sql('BEGIN IMMEDIATE')
            db.execute(select(FormSubmission.id).where(FormSubmission.id == submission_pk).with_for_update()).scalar_one()
            identity = [submission_pk, event_type, occurrence, recipient.group_key, recipient.record_uuid,
                        recipient.email, template_key, subject_template]
            marker = json.dumps({'idempotency_key': sha256(json.dumps(identity).encode()).hexdigest(),
                'event_id': occurrence, 'template': template_key}, sort_keys=True)
            matches = [EmailLog.administrator_message == marker]
            if legacy_confirmation:
                matches.append(EmailLog.administrator_message == f'confirmation_template:platform:{template.id}')
            # A decision about a person is announced once, so a refused delivery must stay
            # retryable; "pending" (SMTP outcome unknown) still blocks a duplicate.
            retry_failed = item_decision_id is not None
            recorded_statuses = (("sent",) if not at_most_once_key else
                                 ("pending", "sent") if retry_failed else ("pending", "sent", "failed"))
            already_sent = db.execute(select(EmailLog.id).where(
                EmailLog.submission_id == submission_pk, EmailLog.event_type == event_type,
                EmailLog.repeatable_group_key == recipient.group_key, EmailLog.repeatable_item_id == recipient.record_uuid,
                EmailLog.to_email == recipient.email, EmailLog.status.in_(recorded_statuses), or_(*matches),
            )).first()
            if already_sent and not force_send:
                db.commit()
                continue
            log_template = template if isinstance(template, MailTemplate) else None
            try:
                if not EMAIL_REGEX.fullmatch(recipient.email):
                    raise ValueError('Niepoprawny adres e-mail odbiorcy.')
                context = self._record_mail_context(recipient, submission, form, definition, extra_context)
                if getattr(frozen_template, 'show_process_status', True) is False:
                    context.update(current_status='', status_label='', process_status_label='')
                html_body, text_body, footer, inline_images = self._render_submission_message(
                    db, form=form, submission=submission, template=frozen_template,
                    context=context, event_type=event_type)
                result = self.dispatch_raw(event_type=event_type, recipient=recipient.email,
                    subject=self.render_subject(subject_template or frozen_template.subject, context),
                    html_body=html_body, text_body=text_body, context=context, db=db, form=form,
                    submission=submission, template=log_template, footer=footer, sent_by_id=sent_by_id,
                    inline_images=inline_images, attachments=attachments or [],
                    at_most_once_marker=marker if at_most_once_key else "",
                    repeatable_group_key=recipient.group_key,
                    repeatable_item_id=recipient.record_uuid, retry_failed=retry_failed)
            except Exception as exc:
                log = self.log_email(db, form=form, submission=submission, template=log_template, to_email=recipient.email,
                    sent_by_id=sent_by_id, event_type=event_type, status='failed', error_message=type(exc).__name__)
                result = MailDispatchResult('failed', recipient.email, error_message=type(exc).__name__, log=log)
            if result.log is not None:
                result.log.repeatable_group_key = recipient.group_key
                result.log.repeatable_item_id = recipient.record_uuid
                result.log.item_decision_id = item_decision_id
                result.log.administrator_message = marker
                for field in ('html_body', 'text_body', 'subject', 'error_message'):
                    setattr(result.log, field, redact_tokens(submission, str(getattr(result.log, field) or '')))
            db.commit()
            results.append(result)
        status = 'failed' if any(result.status == 'failed' for result in results) else 'sent' if any(result.sent for result in results) else 'skipped'
        only = results[0] if len(results) == 1 else None
        return MailDispatchResult(status, recipient=only.recipient if only else '', subject=only.subject if only else '',
            error_message=only.error_message if only else '', log=only.log if only else None, deliveries=tuple(results))

    def dispatch_auto_rejected_by_condition(
        self,
        submission_id: str,
        evaluation: dict,
        *,
        operation_id: str = "",
    ) -> MailDispatchResult:
        message = str(evaluation.get("user_message") or "").strip()
        if not message:
            message = load_default_template("auto_rejected_by_condition").context_defaults["qualification_message"]
        return self._dispatch_special_submission_event(
            submission_id,
            event_type="auto_rejected_by_condition",
            extra_context={
                "qualification_message": message,
                "qualification_message_html": escape(message),
                "qualification_messages": [
                    item["user_message"].strip()
                    for item in evaluation.get("failed_conditions", [])
                    if isinstance(item, dict)
                    and item.get("user_message", "").strip()
                ] or [message],
            },
            operation_id=operation_id,
        )

    def dispatch_returned_for_correction(
        self,
        submission_id: str,
        *,
        reason: str,
        message_to_user: str,
        cleared: bool,
        recipient: str = "",
        operation_id: str = "",
    ) -> MailDispatchResult:
        defaults = load_default_template("returned_for_correction").context_defaults
        clear_info = defaults[
            "correction_clear_info_cleared" if cleared else "correction_clear_info_retained"
        ]
        return self._dispatch_special_submission_event(
            submission_id,
            event_type="returned_for_correction",
            extra_context={
                "correction_reason": reason,
                "correction_reason_html": escape(reason),
                "correction_message": message_to_user,
                "correction_message_html": escape(message_to_user),
                "correction_clear_info": clear_info,
                "correction_clear_info_html": escape(clear_info),
            },
            recipient=recipient,
            include_correction_url=True,
            operation_id=operation_id,
        )

    def _dispatch_special_submission_event(
        self,
        submission_id: str,
        *,
        event_type: str,
        extra_context: dict,
        recipient: str = "",
        include_correction_url: bool = False,
        operation_id: str = "",
    ) -> MailDispatchResult:
        database_url = str(current_app.config.get("DATABASE_URL") or "").strip()
        if not database_url:
            return MailDispatchResult("skipped", error_message="Brak bazy konfiguracji maili.")
        from database import create_session_factory
        from models import Form, FormSubmission
        from sqlalchemy import select

        with create_session_factory(database_url)() as db:
            if operation_id and db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            submission = db.execute(
                select(FormSubmission).where(FormSubmission.submission_id == submission_id)
            ).scalar_one_or_none()
            if submission is None:
                return MailDispatchResult("skipped", error_message="Brak zgłoszenia.")
            form = db.execute(select(Form).where(Form.slug == submission.form_slug)).scalar_one_or_none()
            if form is None:
                return MailDispatchResult("skipped", error_message="Brak formularza.")
            skipped = self._disabled_system_mail_result(db=db, form=form, submission=submission,
                event_type=event_type, recipient=recipient or submission.email, system_mail=True)
            if skipped is not None:
                self._commit_email_log(db)
                return skipped
            template = self.resolve_system_template(db, event_type=event_type, form=form)
            context = dict(extra_context)
            if include_correction_url:
                context["correction_url"] = url_for(
                    "public_forms.correct_submission",
                    slug=submission.form_slug,
                    submission_id=submission.submission_id,
                    token=participant_link_token(submission, purpose='mail'),
                    _external=True,
                )
            result = self.dispatch_to_submission(
                db=db,
                form=form,
                submission=submission,
                template=template,
                to_email=recipient or submission.email,
                subject_template=getattr(template, "subject", ""),
                event_type=event_type,
                files=self.submission_repository.list_submission_files(submission_id),
                extra_context=context,
                event_id=operation_id,
                at_most_once_key=operation_id,
                system_mail=True,
            )
            self._commit_email_log(db)
            return result

    def _commit_email_log(self, db) -> bool:
        try:
            db.commit()
            return True
        except SQLAlchemyError:
            db.rollback()
            current_app.logger.exception(
                "Nie udało się zapisać email_logs. "
                "Sprawdź migracje bazy danych."
            )
            return False

    def log_email(
        self,
        db,
        *,
        form=None,
        submission=None,
        template=None,
        footer=None,
        to_email: str = "",
        subject: str = "",
        sent_by_id: int | None = None,
        status: str = "sent",
        event_type: str = "email_delivery",
        error_message: str = "",
        html_body: str = "",
        text_body: str = "",
    ):
        if db is None:
            return None
        subject, html_body, text_body, error_message = (
            redact_tokens(submission, str(value or ''))
            for value in (subject, html_body, text_body, error_message)
        )
        template_log_id = None
        try:
            from models import EmailLog, MailTemplate
            if isinstance(template, MailTemplate):
                template_log_id = getattr(template, "id", None)

            log = EmailLog(
                form_id=getattr(form, "id", None),
                submission_id=getattr(submission, "id", None),
                public_submission_id=getattr(submission, "submission_id", "") or "",
                to_email=to_email or "",
                subject=subject or "",
                html_body=html_body or "",
                text_body=text_body or "",
                template_id=template_log_id,
                footer_id=getattr(footer, "id", None),
                sent_by_id=sent_by_id,
                status=status,
                event_type=event_type or "email_delivery",
                error_message=error_message or "",
            )
            db.add(log)
            return log
        except Exception:
            log = SimpleNamespace(
                form_id=getattr(form, "id", None),
                submission_id=getattr(submission, "id", None),
                public_submission_id=getattr(submission, "submission_id", "") or "",
                to_email=to_email or "",
                subject=subject or "",
                html_body=html_body or "",
                text_body=text_body or "",
                template_id=template_log_id,
                footer_id=getattr(footer, "id", None),
                sent_by_id=sent_by_id,
                status=status,
                error_message=error_message or "",
            )
            try:
                db.add(log)
            except Exception:
                return None
            return log

    def _layout_for_db(self, db) -> dict[str, Any]:
        if not self.mail_settings_service or db is None:
            return {}
        layout = self.mail_settings_service.get_layout(db)
        logo_id = layout.get("logo_id")
        if logo_id and layout.get("logo_position") != "none":
            from models import Logo

            logo = db.get(Logo, logo_id)
            if logo and logo.active:
                try:
                    logo_path = Path(str(logo.storage_path or ""))
                    content = logo_path.read_bytes() if logo_path.is_file() else b""
                    mime_type = str(logo.mime_type or "").strip().lower()
                    if content and mime_type.startswith("image/"):
                        content_id = f"platform-logo-{logo.id}"
                        layout["logo_url"] = f"cid:{content_id}"
                        layout["_inline_images"] = [{
                            "cid": content_id,
                            "content": content,
                            "mime_type": mime_type,
                            "filename": Path(str(logo.filename or "logo")).name,
                        }]
                    else:
                        current_app.logger.warning(
                            "mail_logo_skipped logo_id=%s reason=asset_unavailable_or_invalid", logo.id
                        )
                except (OSError, ValueError):
                    current_app.logger.warning("mail_logo_skipped logo_id=%s reason=asset_unavailable", logo.id)
        return layout

    def footer_logo_for_email(self, db, footer) -> tuple[str, list[dict[str, Any]]]:
        """Resolve a footer logo to an inline CID attachment, never an external/local img URL."""
        if footer is None:
            return "", []

        logo_id = getattr(footer, "logo_id", None)
        logo_path = str(getattr(footer, "logo_path", "") or "").strip()
        logo = None
        asset_path = None
        mime_type = ""
        filename = "footer-logo"

        if logo_id is not None and db is not None:
            from models import Logo

            logo = db.get(Logo, logo_id)
            if logo and getattr(logo, "active", False):
                asset_path = self._existing_footer_logo_path(getattr(logo, "storage_path", ""))
                mime_type = str(getattr(logo, "mime_type", "") or "").strip().lower()
                filename = Path(str(getattr(logo, "filename", "") or filename)).name
        elif logo_path:
            asset_path = self._existing_footer_logo_path(logo_path)
            filename = Path(logo_path).name or filename

        if asset_path and not mime_type.startswith("image/"):
            mime_type = str(mimetypes.guess_type(filename)[0] or "").lower()

        try:
            content = asset_path.read_bytes() if asset_path and mime_type.startswith("image/") else b""
        except OSError:
            content = b""

        if not content:
            if logo_id is not None or logo_path:
                current_app.logger.warning(
                    "Nie udało się załadować logo stopki mailowej: logo_id=%s, logo_path=%s",
                    logo_id,
                    logo_path,
                )
            return "", []

        return "cid:footer-logo", [{
            "cid": "footer-logo",
            "content": content,
            "mime_type": mime_type,
            "filename": filename,
        }]

    @staticmethod
    def _existing_footer_logo_path(value: object) -> Path | None:
        raw_value = str(value or "").strip()
        if not raw_value or raw_value.lower().startswith(("http://", "https://", "cid:", "data:")):
            return None
        raw_path = Path(raw_value)
        candidates = [raw_path]
        if not raw_path.is_absolute():
            candidates.extend([
                Path(current_app.root_path) / raw_path,
                Path(current_app.config.get("TEMP_DIR", current_app.root_path)) / raw_path,
            ])
        for candidate in candidates:
            try:
                if candidate.is_file():
                    return candidate
            except OSError:
                continue
        return None

    @staticmethod
    def _inline_images_from_layout(layout: dict[str, Any]) -> list[dict[str, Any]]:
        images = layout.get("_inline_images")
        return images if isinstance(images, list) else []
