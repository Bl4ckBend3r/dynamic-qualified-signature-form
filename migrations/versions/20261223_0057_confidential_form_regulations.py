"""Per-form switch that limits who can download the regulation (SEC-015).

Additive: existing forms keep their regulation available as before. Safe to repeat
after an interrupted run (MariaDB commits every DDL statement on its own).

Revision ID: 20261223_0057
Revises: 20261222_0056
"""

from alembic import op
import sqlalchemy as sa


revision = "20261223_0057"
down_revision = "20261222_0056"
branch_labels = None
depends_on = None


def _has_column() -> bool:
    return any(column["name"] == "regulation_is_confidential"
               for column in sa.inspect(op.get_bind()).get_columns("forms"))


def upgrade() -> None:
    if not _has_column():
        with op.batch_alter_table("forms") as batch:
            batch.add_column(sa.Column(
                "regulation_is_confidential", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    if _has_column():
        with op.batch_alter_table("forms") as batch:
            batch.drop_column("regulation_is_confidential")
