"""Revoking panel sessions. The session lives in a signed cookie, so the server keeps what no longer counts.

One session: its identifier goes to ``revoked_admin_sessions``. All sessions of an account:
``User.session_version`` changes and every cookie with another value is refused.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib

from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError

from models import RevokedAdminSession, User

# Longer than any sensible ADMIN_SESSION_MAX_SECONDS, also when it is raised later.
MIN_RETENTION_SECONDS = 30 * 24 * 3600


def _hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def is_revoked(db, session_id: str | None) -> bool:
    return bool(session_id) and db.get(RevokedAdminSession, _hash(str(session_id))) is not None


def revoke_session(db, *, user_id: int, session_id: str | None, max_seconds: int) -> None:
    """End one session and commit. A session without an identifier (older version) ends all of the account."""
    if not session_id:
        db.execute(update(User).where(User.id == user_id).values(session_version=User.session_version + 1))
        db.commit()
        return
    now = datetime.now(timezone.utc)
    db.execute(delete(RevokedAdminSession).where(RevokedAdminSession.expires_at < now))
    db.add(RevokedAdminSession(
        session_hash=_hash(str(session_id)),
        expires_at=now + timedelta(seconds=max(int(max_seconds), MIN_RETENTION_SECONDS)),
    ))
    try:
        db.commit()
    except IntegrityError:  # The same session was signed out twice at the same moment.
        db.rollback()
        if not is_revoked(db, session_id):
            raise


def revoke_all_sessions(user: User) -> None:
    """End every session of the account; the caller commits."""
    user.session_version = int(user.session_version or 0) + 1
