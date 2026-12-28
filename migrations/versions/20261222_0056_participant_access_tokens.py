"""Hashed, expiring, revocable participant access tokens (SEC-021).

Creates ``participant_access_tokens`` and stores a SHA-256 digest of every existing
``form_submissions.access_token`` there, valid for PARTICIPANT_TOKEN_TTL_DAYS
(default 90) from the upgrade, so links already sent keep working until then.

The plaintext column is NOT cleared here: that is a separate, later revision, run
after the hashed tokens are verified. Downgrade drops the table only.

Revision ID: 20261222_0056
Revises: 20261222_0055
"""

from datetime import datetime, timedelta, timezone
import hashlib
import os

from alembic import op
import sqlalchemy as sa


revision = "20261222_0056"
down_revision = "20261222_0055"
branch_labels = None
depends_on = None


def _ttl_days() -> int:
    try:
        return max(0, int(os.getenv("PARTICIPANT_TOKEN_TTL_DAYS", "90")))
    except ValueError:
        return 90


def upgrade() -> None:
    op.create_table(
        "participant_access_tokens",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "submission_id", sa.Integer(),
            sa.ForeignKey("form_submissions.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("purpose", sa.String(40), nullable=False, server_default="link"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_participant_access_tokens_submission", "participant_access_tokens", ["submission_id"])

    bind = op.get_bind()
    now = datetime.now(timezone.utc)
    ttl = _ttl_days()
    expires_at = now + timedelta(days=ttl) if ttl else None
    tokens = sa.table(
        "participant_access_tokens",
        sa.column("submission_id", sa.Integer()), sa.column("token_hash", sa.String()),
        sa.column("purpose", sa.String()), sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("expires_at", sa.DateTime(timezone=True)),
    )
    rows = bind.execute(sa.text(
        "SELECT id, access_token FROM form_submissions WHERE access_token IS NOT NULL AND access_token <> ''"
    ))
    seen: set[str] = set()
    batch = []
    for submission_id, token in rows:
        digest = hashlib.sha256(str(token).strip().encode("utf-8")).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        batch.append({"submission_id": submission_id, "token_hash": digest, "purpose": "legacy",
                      "created_at": now, "expires_at": expires_at})
        if len(batch) >= 500:
            op.bulk_insert(tokens, batch)
            batch = []
    if batch:
        op.bulk_insert(tokens, batch)


def downgrade() -> None:
    # No separate drop_index: MariaDB refuses it (error 1553, the foreign key needs the index).
    op.drop_table("participant_access_tokens")
