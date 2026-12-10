"""Allow each form mail template to omit the submission details section.

Revision ID: 20261210_0053
Revises: 1adc8f43d3a1
"""

from alembic import op
import sqlalchemy as sa


revision = "20261210_0053"
down_revision = "1adc8f43d3a1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "mail_templates",
        sa.Column("include_submission_details", sa.Boolean(), nullable=False, server_default=sa.true()),
    )


def downgrade() -> None:
    op.drop_column("mail_templates", "include_submission_details")
