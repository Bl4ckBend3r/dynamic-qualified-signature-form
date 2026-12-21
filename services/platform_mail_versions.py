"""Drafts, activation and history of platform messages.

Sending reads only ``PlatformMailTemplate`` (``MailDispatchService.resolve_system_template``), so a
draft never reaches a recipient. Activation updates the history and the live row in the caller's
transaction: the caller commits once, so both change together or not at all.
Methods never commit and never delete history.
"""
from __future__ import annotations

import difflib
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select

from models import PlatformMailTemplate, PlatformMailTemplateVersion
from services.mail_template_service import sanitize_content_html
from services.system_mail_registry import SYSTEM_MAIL_BY_ID, SystemMailTemplateError, load_default_template

STATUS_LABELS = {"draft": "Wersja robocza", "active": "Aktywna", "archived": "Archiwalna", "discarded": "Odrzucona wersja robocza"}
SOURCE_LABELS = {
    "editor": "Edytor", "legacy": "Treść sprzed historii wersji", "default": "Treść domyślna z plików",
    "restore": "Przywrócona wersja", "import": "Import", "smtp_page": "Strona ustawień poczty",
    "classic": "Formularz bez skryptów", "duplicate": "Kopia",
}


class VersionConflict(Exception):
    """The draft changed after the editor read it."""

    def __init__(self, draft: PlatformMailTemplateVersion | None):
        super().__init__("draft changed")
        self.draft = draft


def clean_content(subject: str, html_body: str, text_body: str) -> tuple[str, str, str]:
    return str(subject or "").strip(), sanitize_content_html(str(html_body or "").strip()), str(text_body or "").strip()


class PlatformMailVersionService:
    @staticmethod
    def live(db, mail_type_id: str) -> PlatformMailTemplate | None:
        return db.execute(select(PlatformMailTemplate).where(
            PlatformMailTemplate.template_type == mail_type_id)).scalar_one_or_none()

    @staticmethod
    def versions(db, mail_type_id: str) -> list[PlatformMailTemplateVersion]:
        return list(db.execute(select(PlatformMailTemplateVersion).where(
            PlatformMailTemplateVersion.template_type == mail_type_id,
        ).order_by(PlatformMailTemplateVersion.number.desc())).scalars())

    @staticmethod
    def _one(db, mail_type_id: str, status: str) -> PlatformMailTemplateVersion | None:
        return db.execute(select(PlatformMailTemplateVersion).where(
            PlatformMailTemplateVersion.template_type == mail_type_id,
            PlatformMailTemplateVersion.status == status,
        ).order_by(PlatformMailTemplateVersion.number.desc())).scalars().first()

    def draft(self, db, mail_type_id: str) -> PlatformMailTemplateVersion | None:
        return self._one(db, mail_type_id, "draft")

    def active(self, db, mail_type_id: str) -> PlatformMailTemplateVersion | None:
        return self._one(db, mail_type_id, "active")

    @staticmethod
    def _next_number(db, mail_type_id: str) -> int:
        current = db.execute(select(func.max(PlatformMailTemplateVersion.number)).where(
            PlatformMailTemplateVersion.template_type == mail_type_id)).scalar()
        return int(current or 0) + 1

    def _new(self, db, mail_type_id: str, *, status: str, subject: str, html_body: str, text_body: str,
             source: str, note: str, user_id: int | None) -> PlatformMailTemplateVersion:
        version = PlatformMailTemplateVersion(
            template_type=mail_type_id, number=self._next_number(db, mail_type_id), status=status,
            subject=subject, html_body=html_body, text_body=text_body, source=source,
            change_note=str(note or "")[:500], created_by_user_id=user_id, revision=1,
        )
        db.add(version)
        db.flush()
        return version

    def _retire_active(self, db, mail_type_id: str, user_id: int | None) -> None:
        """Archive the content that is sent now, also when it predates the history."""
        active = self.active(db, mail_type_id)
        if active is not None:
            active.status = "archived"
            return
        self._snapshot_legacy(db, mail_type_id, user_id)

    def _snapshot_legacy(self, db, mail_type_id: str, user_id: int | None) -> None:
        """Keep content saved before the history existed, as its first (archived) version."""
        live = self.live(db, mail_type_id)
        has_history = db.execute(select(PlatformMailTemplateVersion.id).where(
            PlatformMailTemplateVersion.template_type == mail_type_id).limit(1)).first() is not None
        if live is not None and not has_history:
            self._new(db, mail_type_id, status="archived", subject=live.subject, html_body=live.html_body,
                      text_body=live.text_body, source="legacy", note="", user_id=live.updated_by_user_id or user_id)

    def save_draft(self, db, mail_type_id: str, *, subject: str, html_body: str, text_body: str, user_id: int | None,
                   base_revision: int | None, note: str = "", source: str = "editor",
                   overwrite: bool = False) -> PlatformMailTemplateVersion:
        """Create or update the single draft. ``base_revision`` 0 means "no draft when I started"."""
        if mail_type_id not in SYSTEM_MAIL_BY_ID:
            raise KeyError(mail_type_id)
        subject, html_body, text_body = clean_content(subject, html_body, text_body)
        draft = self.draft(db, mail_type_id)
        expected = int(base_revision or 0)
        if not overwrite and (draft.revision if draft else 0) != expected:
            raise VersionConflict(draft)
        if draft is None:
            self._snapshot_legacy(db, mail_type_id, user_id)
            return self._new(db, mail_type_id, status="draft", subject=subject, html_body=html_body,
                             text_body=text_body, source=source, note=note, user_id=user_id)
        draft.subject, draft.html_body, draft.text_body = subject, html_body, text_body
        draft.change_note = str(note or draft.change_note)[:500]
        draft.source = source if source != "editor" else draft.source
        draft.revision += 1
        draft.created_by_user_id = user_id
        db.flush()
        return draft

    def activate(self, db, mail_type_id: str, *, base_revision: int, user_id: int | None,
                 note: str = "") -> PlatformMailTemplateVersion:
        draft = self.draft(db, mail_type_id)
        if draft is None or draft.revision != int(base_revision or 0):
            raise VersionConflict(draft)
        self._retire_active(db, mail_type_id, user_id)
        return self._make_live(db, draft, user_id=user_id, note=note)

    def _make_live(self, db, version: PlatformMailTemplateVersion, *, user_id: int | None, note: str = "") -> PlatformMailTemplateVersion:
        now = datetime.now(timezone.utc)
        version.status = "active"
        version.activated_at = now
        version.activated_by_user_id = user_id
        if note:
            version.change_note = str(note)[:500]
        live = self.live(db, version.template_type)
        if live is None:
            # Same title the old editor gave a new row: the heading of the default message.
            try:
                title = load_default_template(version.template_type).content_title
            except SystemMailTemplateError:
                title = ""
            live = PlatformMailTemplate(template_type=version.template_type,
                                        name=title or SYSTEM_MAIL_BY_ID[version.template_type].name)
            db.add(live)
        live.subject, live.html_body, live.text_body = version.subject, version.html_body, version.text_body
        live.is_active = True
        live.updated_by_user_id = user_id
        db.flush()
        return version

    def save_and_activate(self, db, mail_type_id: str, *, subject: str, html_body: str, text_body: str,
                          user_id: int | None, source: str, note: str = "") -> PlatformMailTemplateVersion:
        """Direct publication (form without scripts, settings page). An open draft is left untouched."""
        subject, html_body, text_body = clean_content(subject, html_body, text_body)
        self._retire_active(db, mail_type_id, user_id)
        version = self._new(db, mail_type_id, status="active", subject=subject, html_body=html_body,
                            text_body=text_body, source=source, note=note, user_id=user_id)
        return self._make_live(db, version, user_id=user_id)

    def record_live_change(self, db, live: PlatformMailTemplate, *, user_id: int | None, source: str) -> None:
        """Keep the history complete when another page changed the live row directly."""
        active = self.active(db, live.template_type)
        if active is not None and (active.subject, active.html_body, active.text_body) == (live.subject, live.html_body, live.text_body):
            return
        if active is not None:
            active.status = "archived"
        version = self._new(db, live.template_type, status="active", subject=live.subject, html_body=live.html_body,
                            text_body=live.text_body, source=source, note="", user_id=user_id)
        version.activated_at = datetime.now(timezone.utc)
        version.activated_by_user_id = user_id
        db.flush()

    def discard_draft(self, db, mail_type_id: str, *, base_revision: int) -> None:
        draft = self.draft(db, mail_type_id)
        if draft is None or draft.revision != int(base_revision or 0):
            raise VersionConflict(draft)
        draft.status = "discarded"
        db.flush()

    def remove_override(self, db, mail_type_id: str, *, user_id: int | None) -> bool:
        """Stop using own content: the message returns to the file default. History keeps the content."""
        live = self.live(db, mail_type_id)
        if live is None:
            return False
        self._retire_active(db, mail_type_id, user_id)
        db.delete(live)
        db.flush()
        return True

    def get(self, db, mail_type_id: str, version_id: int) -> PlatformMailTemplateVersion | None:
        version = db.get(PlatformMailTemplateVersion, version_id)
        # The type is part of the address: a version of another message is never served (IDOR).
        return version if version is not None and version.template_type == mail_type_id else None

    @staticmethod
    def default_content(mail_type_id: str) -> dict[str, str]:
        default = load_default_template(mail_type_id)
        return {"subject": default.subject, "html_body": default.html_body, "text_body": default.text_body}


def version_payload(version: PlatformMailTemplateVersion) -> dict[str, Any]:
    author = getattr(version.created_by, "email", "") if version.created_by_user_id else ""
    return {
        "id": version.id, "number": version.number, "status": version.status,
        "status_label": STATUS_LABELS.get(version.status, version.status),
        "source_label": SOURCE_LABELS.get(version.source, version.source),
        "note": version.change_note, "author": author, "revision": version.revision,
        "created_at": _iso(version.created_at), "activated_at": _iso(version.activated_at),
        "subject": version.subject, "html_body": version.html_body, "text_body": version.text_body,
    }


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


_TOKEN = re.compile(r"<[^>]+>|\{\{.*?\}\}|\{%.*?%\}|\w+|\s+|[^\w\s]", re.S)


def diff_tokens(before: str, after: str) -> list[list[str]]:
    """Word-level comparison: ``[["same"|"added"|"removed", text], ...]``."""
    old, new = _TOKEN.findall(before or ""), _TOKEN.findall(after or "")
    result: list[list[str]] = []
    for op, a1, a2, b1, b2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if op == "equal":
            result.append(["same", "".join(old[a1:a2])])
            continue
        if a2 > a1:
            result.append(["removed", "".join(old[a1:a2])])
        if b2 > b1:
            result.append(["added", "".join(new[b1:b2])])
    return result
