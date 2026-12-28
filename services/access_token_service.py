"""Participant access tokens (SEC-021).

Tokens come from ``secrets.token_urlsafe(32)`` (256 bits) and, with a database, are
stored only as SHA-256 digests in ``participant_access_tokens`` with an expiry and a
revocation time. Each link handed out (e-mail, panel) gets its own token, so a new
link never breaks one already sent. A plain digest (no pepper) is enough for
256-bit random values and survives SECRET_KEY rotation.

Legacy fallback: a plaintext ``form_submissions.access_token`` without a digest row
(written by an older application version after revision 20261222_0056) is accepted
only within the token lifetime counted from the submission's creation, and is read
from the database, never from the caller. Once a digest row exists, only the row
decides.

Without a database (CSV/Nextcloud) the digests live in the row's ``access_tokens`` column as
JSON (``h`` digest, ``p`` purpose, ``e`` expiry, ``r`` revocation) and follow the same rules;
changes go through the repository's atomic ``mutate``. Plaintext tokens of older rows keep
working until they expire or are revoked.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import secrets
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_TTL_DAYS = 90
# Links rendered in the admin panel are re-issued on every view: keep them short-lived.
PURPOSE_TTL_DAYS = {"admin_view": 1}
# Newest rows kept per submission; issuing another one deletes the oldest (page refreshes).
PURPOSE_MAX_ROWS = {"admin_view": 10}
PREVIEW_TOKEN = "podglad"


@contextmanager
def preview_link_tokens():
    """Links built inside get a placeholder: a message preview must not create credentials."""
    from flask import g

    previous = g.get("_participant_link_preview", False)
    g._participant_link_preview = True
    try:
        yield
    finally:
        g._participant_link_preview = previous


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _public_id(submission: Any) -> str:
    if isinstance(submission, str):
        return submission.strip()
    if isinstance(submission, dict):
        row = submission.get("row") if isinstance(submission.get("row"), dict) else submission
        return str(row.get("submission_id") or submission.get("submission_id") or "").strip()
    return str(getattr(submission, "submission_id", "") or "").strip()


def _legacy_token(submission: Any) -> str:
    if isinstance(submission, dict):
        row = submission.get("row") if isinstance(submission.get("row"), dict) else submission
        return str(row.get("access_token") or submission.get("access_token") or "").strip()
    return str(getattr(submission, "access_token", "") or "").strip()


def _row_created_at(submission: Any) -> datetime | None:
    """Creation time of a CSV row; None when the row does not say."""
    if not isinstance(submission, dict):
        return None
    row = submission.get("row") if isinstance(submission.get("row"), dict) else submission
    value = row.get("created_at") or submission.get("created_at")
    if isinstance(value, datetime):
        return _aware(value)
    text = str(value or "").strip()
    for parse in (datetime.fromisoformat, lambda item: datetime.strptime(item, "%d.%m.%Y")):
        try:
            return _aware(parse(text))
        except ValueError:
            continue
    return None


class AccessTokenService:
    def __init__(self, *, session_factory=None, ttl_days: int = DEFAULT_TTL_DAYS, row_store=None) -> None:
        self.session_factory = session_factory
        self.row_store = row_store  # CsvSubmissionRepository, only without a database
        self.ttl_days = max(0, int(ttl_days))

    def configure(self, *, session_factory=None, ttl_days: int | None = None) -> None:
        self.session_factory = session_factory
        if ttl_days is not None:
            self.ttl_days = max(0, int(ttl_days))

    @property
    def hashed_storage(self) -> bool:
        return self.session_factory is not None

    @property
    def row_storage(self) -> bool:
        return self.session_factory is None and self.row_store is not None

    @staticmethod
    def _entries(row: Any) -> list[dict]:
        try:
            entries = json.loads(str((row or {}).get("access_tokens") or "[]"))
        except (TypeError, ValueError):
            return []
        return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []

    @staticmethod
    def _entry_state(entry: dict) -> str:
        """"" when the token is valid, otherwise the reason; anything unreadable counts as expired."""
        if entry.get("r"):
            return "revoked"
        if entry.get("e") is None:
            return ""
        try:
            return "" if _aware(datetime.fromisoformat(str(entry["e"]))) > datetime.now(timezone.utc) else "expired"
        except ValueError:
            return "expired"

    def new_row_tokens(self, *, purpose: str = "link", ttl_days: int | None = None, row: Any = None) -> tuple[str, str]:
        """Raw token and the new ``access_tokens`` value of ``row``.

        Dead entries are dropped: an unknown digest is rejected just the same. The exception is
        the digest of a plaintext token still in the row, which would otherwise come back to life.
        """
        raw, expires_at = self.generate_token(), self._expires_at(ttl_days)
        plaintext = self.hash_token(str((row or {}).get("access_token") or ""))
        entries = [entry for entry in self._entries(row)
                   if not self._entry_state(entry) or entry.get("h") == plaintext]
        entries.append({"h": self.hash_token(raw), "p": str(purpose or "link")[:40],
                        "e": expires_at.isoformat() if expires_at else None})
        limit = PURPOSE_MAX_ROWS.get(purpose)
        if limit:
            surplus = [entry for entry in entries if entry.get("p") == purpose][:-limit]
            entries = [entry for entry in entries if entry not in surplus]
        return raw, json.dumps(entries, separators=(",", ":"))

    @staticmethod
    def generate_token() -> str:
        return secrets.token_urlsafe(32)

    @staticmethod
    def hash_token(raw_token: str) -> str:
        return hashlib.sha256(str(raw_token or "").strip().encode("utf-8")).hexdigest()

    def _expires_at(self, ttl_days: int | None) -> datetime | None:
        days = self.ttl_days if ttl_days is None else max(0, int(ttl_days))
        return datetime.now(timezone.utc) + timedelta(days=days) if days else None

    def _with_session(self, db, callback):
        if db is not None:
            return callback(db)
        with self.session_factory.begin() as session:
            return callback(session)

    def new_record(self, *, purpose: str = "link", ttl_days: int | None = None):
        """Raw token and its unsaved row, for a caller that stores both in its own transaction."""
        from models import ParticipantAccessToken

        raw = self.generate_token()
        return raw, ParticipantAccessToken(
            token_hash=self.hash_token(raw), purpose=str(purpose or "link")[:40],
            expires_at=self._expires_at(ttl_days),
        )

    @staticmethod
    def _submission_session(submission: Any):
        """Session of an ORM submission: a second transaction would wait on its row lock."""
        from models import FormSubmission

        if not isinstance(submission, FormSubmission):
            return None
        from sqlalchemy.orm import object_session

        return object_session(submission)

    def issue(self, submission: Any, *, purpose: str = "link", ttl_days: int | None = None, db=None) -> str:
        """Create a new token for ``submission`` and store only its digest."""
        if self.row_storage:
            issued = []

            def add(row):
                raw_token, value = self.new_row_tokens(purpose=purpose, ttl_days=ttl_days, row=row)
                issued[:] = [raw_token]  # The last attempt is the one that was saved.
                return {"access_tokens": value}

            if not self.row_store.mutate(_public_id(submission), add):
                raise LookupError("Submission not found for participant token.")
            return issued[0]
        if not self.hashed_storage:
            raise RuntimeError("Hashed participant tokens require a database or a row store.")
        from sqlalchemy import select

        from models import FormSubmission

        public_id = _public_id(submission)
        raw, record = self.new_record(purpose=purpose, ttl_days=ttl_days)
        if db is None:
            db = self._submission_session(submission)

        def store(session):
            internal_id = getattr(submission, "id", None) if isinstance(submission, FormSubmission) else None
            if internal_id is None:
                internal_id = session.execute(
                    select(FormSubmission.id).where(FormSubmission.submission_id == public_id)
                ).scalar_one_or_none()
            if internal_id is None:
                raise LookupError("Submission not found for participant token.")
            record.submission_id = internal_id
            session.add(record)
            session.flush()
            self._trim(session, internal_id, record.purpose)

        self._with_session(db, store)
        return raw

    @staticmethod
    def _trim(session, internal_id: int, purpose: str) -> None:
        limit = PURPOSE_MAX_ROWS.get(purpose)
        if not limit:
            return
        from sqlalchemy import delete, select

        from models import ParticipantAccessToken

        # Select first: MariaDB rejects a LIMIT subquery inside DELETE ... IN.
        stale = session.execute(
            select(ParticipantAccessToken.id)
            .where(ParticipantAccessToken.submission_id == internal_id, ParticipantAccessToken.purpose == purpose)
            .order_by(ParticipantAccessToken.id.desc()).offset(limit).limit(500)
        ).scalars().all()
        if stale:
            session.execute(delete(ParticipantAccessToken).where(ParticipantAccessToken.id.in_(stale))
                            .execution_options(synchronize_session=False))

    def _is_live(self, submission: Any, raw: str, db=None) -> bool:
        """Whether a cached token still has a valid row (its transaction may have rolled back)."""
        if self.row_storage:
            return self.verify_required_token(submission, raw)
        from sqlalchemy import select

        from models import ParticipantAccessToken

        db = db if db is not None else self._submission_session(submission)

        def check(session):
            row = session.execute(
                select(ParticipantAccessToken.expires_at, ParticipantAccessToken.revoked_at)
                .where(ParticipantAccessToken.token_hash == self.hash_token(raw))
            ).one_or_none()
            if row is None or row.revoked_at is not None:
                return False
            return row.expires_at is None or _aware(row.expires_at) > datetime.now(timezone.utc)

        return self._with_session(db, check)

    def link_token(self, submission: Any, *, purpose: str = "link", db=None) -> str:
        """Token to embed in a participant link; one per submission and purpose per request."""
        if not self.hashed_storage and not self.row_storage:
            return _legacy_token(submission)
        cache = None
        try:
            from flask import g, has_app_context

            if has_app_context():
                if g.get("_participant_link_preview", False):
                    return PREVIEW_TOKEN
                cache = g.setdefault("_participant_link_tokens", {})
        except Exception:  # pragma: no cover - flask is always installed here
            cache = None
        key = (_public_id(submission), purpose)
        if cache is not None and key in cache and self._is_live(submission, cache[key], db=db):
            return cache[key]
        raw = self.issue(submission, purpose=purpose, ttl_days=PURPOSE_TTL_DAYS.get(purpose), db=db)
        if cache is not None:
            cache[key] = raw
        return raw

    def issued_tokens(self, submission: Any) -> list[str]:
        """Raw tokens of ``submission`` known in this request, for log redaction."""
        tokens = [_legacy_token(submission)]
        try:
            from flask import g, has_app_context

            if has_app_context():
                public_id = _public_id(submission)
                tokens.extend(value for (sid, _), value in g.get("_participant_link_tokens", {}).items()
                              if sid == public_id)
        except Exception:  # pragma: no cover
            pass
        return [token for token in dict.fromkeys(tokens) if token]

    def verify_required_token(self, submission: Any, token: str | None) -> bool:
        provided = str(token or "").strip()
        if not provided:
            return False
        if self.hashed_storage:
            from sqlalchemy import select

            from models import FormSubmission, ParticipantAccessToken

            public_id = _public_id(submission)
            with self.session_factory() as session:
                record = session.execute(
                    select(ParticipantAccessToken)
                    .join(FormSubmission, FormSubmission.id == ParticipantAccessToken.submission_id)
                    .where(ParticipantAccessToken.token_hash == self.hash_token(provided),
                           FormSubmission.submission_id == public_id)
                ).scalar_one_or_none()
                if record is not None:
                    now = datetime.now(timezone.utc)
                    expires_at = _aware(record.expires_at)
                    valid = record.revoked_at is None and (expires_at is None or expires_at > now)
                    if not valid:
                        logger.info("participant_token_rejected reason=%s",
                                    "revoked" if record.revoked_at else "expired")
                    return valid
                legacy = session.execute(
                    select(FormSubmission.access_token, FormSubmission.created_at)
                    .where(FormSubmission.submission_id == public_id)
                ).one_or_none()
            expected = str(legacy.access_token or "").strip() if legacy else ""
            if not expected or not secrets.compare_digest(expected.encode(), provided.encode()):
                return False
            if self.ttl_days and _aware(legacy.created_at) + timedelta(days=self.ttl_days) <= datetime.now(timezone.utc):
                logger.info("participant_token_rejected reason=legacy_expired")
                return False
            return True
        if self.row_storage:
            # The stored row, not the caller's copy: a revocation counts at once.
            submission = self.row_store.get_by_id(_public_id(submission)) or {}
            digest = self.hash_token(provided)
            for entry in self._entries(submission):
                if secrets.compare_digest(str(entry.get("h") or "").encode(), digest.encode()):
                    state = self._entry_state(entry)
                    if state:
                        logger.info("participant_token_rejected reason=%s", state)
                    return not state
        expected = _legacy_token(submission)
        if not expected or not secrets.compare_digest(expected.encode(), provided.encode()):
            return False
        created_at = _row_created_at(submission)
        if self.ttl_days and created_at and created_at + timedelta(days=self.ttl_days) <= datetime.now(timezone.utc):
            logger.info("participant_token_rejected reason=legacy_expired")
            return False
        return True

    def revoke(self, submission: Any, *, db=None) -> int:
        """Revoke every live token of ``submission``, including the legacy plaintext one."""
        if self.row_storage:
            count = 0

            def close(row):
                nonlocal count
                entries, now = self._entries(row), datetime.now(timezone.utc).isoformat()
                live = [entry for entry in entries if not self._entry_state(entry)]
                count = len(live)
                for entry in live:
                    entry["r"] = now
                return {"access_tokens": json.dumps(entries, separators=(",", ":")), "access_token": ""}

            return count if self.row_store.mutate(_public_id(submission), close) else 0
        if not self.hashed_storage:
            return 0
        from sqlalchemy import select, update

        from models import FormSubmission, ParticipantAccessToken

        public_id = _public_id(submission)

        def run(session):
            internal_id = session.execute(
                select(FormSubmission.id).where(FormSubmission.submission_id == public_id)
            ).scalar_one_or_none()
            if internal_id is None:
                return 0
            result = session.execute(
                update(ParticipantAccessToken)
                .where(ParticipantAccessToken.submission_id == internal_id,
                       ParticipantAccessToken.revoked_at.is_(None))
                .values(revoked_at=datetime.now(timezone.utc))
            )
            session.execute(update(FormSubmission).where(FormSubmission.id == internal_id).values(access_token=""))
            return int(result.rowcount or 0)

        return self._with_session(db, run)

    def purge(self, *, retention_days: int = 30, batch_size: int = 500, dry_run: bool = False) -> int:
        """Delete rows expired or revoked more than ``retention_days`` ago.

        A deleted digest is simply unknown, so the link stays rejected. The one way back
        would be the plaintext column: rows copied from it (``legacy``) are kept until
        that column is empty.
        """
        if not self.hashed_storage:
            return 0
        from sqlalchemy import and_, delete, func, or_, select

        from models import FormSubmission, ParticipantAccessToken

        token = ParticipantAccessToken
        cutoff = datetime.now(timezone.utc) - timedelta(days=max(0, int(retention_days)))
        removable = and_(
            or_(token.expires_at < cutoff, token.revoked_at < cutoff),
            or_(token.purpose != "legacy", FormSubmission.access_token == ""),
        )
        joined = select(token.id).join(FormSubmission, FormSubmission.id == token.submission_id).where(removable)
        if dry_run:
            with self.session_factory() as session:
                return int(session.execute(select(func.count()).select_from(joined.subquery())).scalar_one())
        deleted = 0
        while True:
            # Short transactions, ids first: portable to MariaDB and light on locks.
            with self.session_factory.begin() as session:
                ids = session.execute(joined.order_by(token.id).limit(batch_size)).scalars().all()
                if not ids:
                    return deleted
                session.execute(delete(token).where(token.id.in_(ids)).execution_options(synchronize_session=False))
            deleted += len(ids)


def _service() -> AccessTokenService | None:
    try:
        from flask import current_app, has_app_context

        if has_app_context():
            services = current_app.extensions.get("services")
            return getattr(services, "access_token_service", None)
    except Exception:  # pragma: no cover
        return None
    return None


def participant_link_token(submission: Any, *, purpose: str = "link", db=None) -> str:
    """Token for a participant link built now (e-mail, panel); see AccessTokenService.link_token."""
    service = _service()
    if service is None:
        return _legacy_token(submission)
    try:
        return service.link_token(submission, purpose=purpose, db=db)
    except LookupError:
        # Preview objects and unsaved submissions have no row to bind a token to.
        return _legacy_token(submission)


def issued_link_tokens(submission: Any) -> list[str]:
    """Every raw token of ``submission`` that may appear in text built in this request."""
    service = _service()
    if service is None:
        token = _legacy_token(submission)
        return [token] if token else []
    return service.issued_tokens(submission)


def redact_tokens(submission: Any, value: Any) -> Any:
    if not isinstance(value, str):
        return value
    for token in issued_link_tokens(submission):
        value = value.replace(token, "[redacted]")
    return value
