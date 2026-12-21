"""History, drafts and activation of platform messages.

Additive only: the live content stays in ``platform_mail_templates`` and is not changed.
Downgrade drops the history table; the active content of every message remains intact.

Revision ID: 20261221_0054
Revises: 20261210_0053
"""

from alembic import op
import sqlalchemy as sa


revision = "20261221_0054"
down_revision = "20261210_0053"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "platform_mail_template_versions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("template_type", sa.String(length=128), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="draft"),
        sa.Column("subject", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("html_body", sa.Text(), nullable=False),
        sa.Column("text_body", sa.Text(), nullable=False),
        sa.Column("change_note", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("source", sa.String(length=32), nullable=False, server_default="editor"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("activated_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("template_type", "number", name="uq_platform_mail_template_versions_number"),
    )
    op.create_index(
        "ix_platform_mail_template_versions_type_status",
        "platform_mail_template_versions",
        ["template_type", "status"],
    )


def downgrade() -> None:
    op.drop_index("ix_platform_mail_template_versions_type_status", table_name="platform_mail_template_versions")
    op.drop_table("platform_mail_template_versions")
