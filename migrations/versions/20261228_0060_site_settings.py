"""Settings of the public site; the first one is the look of its pages.

Additive and safe to repeat.

Revision ID: 20261228_0060
Revises: 20261224_0059
"""

from alembic import op
import sqlalchemy as sa


revision = "20261228_0060"
down_revision = "20261224_0059"
branch_labels = None
depends_on = None

TABLE = "site_settings"


def upgrade() -> None:
    if TABLE not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table(
            TABLE,
            sa.Column("key", sa.String(64), primary_key=True),
            sa.Column("value", sa.String(255), nullable=False),
        )


def downgrade() -> None:
    if TABLE in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(TABLE)
