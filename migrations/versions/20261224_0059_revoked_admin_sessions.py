"""Signed-out sessions of the admin panel (SEC-042), so signing out ends one session only.

Additive and safe to repeat. The number follows 0058 because that revision already exists
in ``migrations/pending``; in the active chain this one comes directly after 0057.

Revision ID: 20261224_0059
Revises: 20261223_0057
"""

from alembic import op
import sqlalchemy as sa


revision = "20261224_0059"
down_revision = "20261223_0057"
branch_labels = None
depends_on = None

TABLE = "revoked_admin_sessions"


def upgrade() -> None:
    if TABLE not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table(
            TABLE,
            sa.Column("session_hash", sa.String(64), primary_key=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade() -> None:
    # An older application does not know the list: end every session instead of reviving copied cookies.
    op.execute(sa.text("UPDATE users SET session_version = session_version + 1"))
    if TABLE in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(TABLE)
