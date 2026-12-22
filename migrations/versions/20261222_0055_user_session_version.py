"""Per-user session version used to sign out other sessions after a password change.

Additive only: existing rows get 0, which matches sessions issued before this revision,
so nobody is signed out by the upgrade itself. Downgrade drops the column.

Revision ID: 20261222_0055
Revises: 20261221_0054
"""

from alembic import op
import sqlalchemy as sa


revision = "20261222_0055"
down_revision = "20261221_0054"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("session_version", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("session_version")
