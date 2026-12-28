"""Clear plaintext participant tokens from ``form_submissions.access_token`` (SEC-021).

NOT ACTIVE: this directory is outside Alembic's ``versions``, so ``alembic upgrade head``
(also the one run by docker compose) never clears data by accident. To apply it, with the
owner's consent and after a backup, move the file to ``migrations/versions`` and run
``alembic upgrade head``. Set ``down_revision`` to the current head if newer revisions exist.

Every plaintext token gets its SHA-256 digest first, so links already sent keep working
until they expire. A digest missing here comes from an older application version running
after 20261222_0056; it gets the lifetime the application already applies to such tokens
(counted from the submission's creation), never a fresh one. Existing digests, including
expired and revoked ones, are left alone.

Downgrade does nothing: digests cannot be turned back into tokens, and none are restored.
Going below 20261222_0056 afterwards would leave no way to open links already sent.

Revision ID: 20261224_0058
Revises: 20261224_0059
"""

from datetime import datetime, timedelta, timezone
import hashlib
import logging
import os

from alembic import op
import sqlalchemy as sa


revision = "20261224_0058"
down_revision = "20261224_0059"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")
BATCH = 500


def _ttl_days() -> int:
    try:
        return max(0, int(os.getenv("PARTICIPANT_TOKEN_TTL_DAYS", "90")))
    except ValueError:
        return 90


def upgrade() -> None:
    bind = op.get_bind()
    stamp = sa.DateTime(timezone=True)
    submissions = sa.table("form_submissions", sa.column("id", sa.Integer()),
                           sa.column("access_token", sa.String()), sa.column("created_at", stamp))
    tokens = sa.table(
        "participant_access_tokens", sa.column("submission_id", sa.Integer()), sa.column("token_hash", sa.String()),
        sa.column("purpose", sa.String()), sa.column("created_at", stamp), sa.column("expires_at", stamp))
    now, ttl = datetime.now(timezone.utc), _ttl_days()
    last_id = cleared = added = shared = 0
    while True:
        rows = bind.execute(
            sa.select(submissions).where(submissions.c.id > last_id, submissions.c.access_token != "")
            .order_by(submissions.c.id).limit(BATCH)).all()
        if not rows:
            break
        last_id = rows[-1].id
        digests = {row.id: hashlib.sha256(str(row.access_token).strip().encode("utf-8")).hexdigest() for row in rows}
        owners = dict(bind.execute(
            sa.select(tokens.c.token_hash, tokens.c.submission_id)
            .where(tokens.c.token_hash.in_(set(digests.values())))).all())
        missing = []
        for row in rows:
            digest = digests[row.id]
            if digest not in owners:
                created = row.created_at or now
                missing.append({"submission_id": row.id, "token_hash": digest, "purpose": "legacy",
                                "created_at": now, "expires_at": created + timedelta(days=ttl) if ttl else None})
                owners[digest] = row.id
            elif owners[digest] != row.id:
                shared += 1  # One token for two submissions was a defect; the second link stops working.
        if missing:
            op.bulk_insert(tokens, missing)
        bind.execute(sa.update(submissions).where(submissions.c.id.in_(list(digests))).values(access_token=""))
        cleared += len(rows)
        added += len(missing)
    logger.info("participant_tokens_cleared rows=%s digests_added=%s shared_tokens=%s", cleared, added, shared)


def downgrade() -> None:
    """Plaintext tokens are never restored."""
