"""OE Workspace drafts: one Draft OE per Pengadaan, Draft or Selesai

Revision ID: 0011_oe_workspace_draft
Revises: 0010
Create Date: 2026-11-28 01:26:51.384097
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011_oe_workspace_draft"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "oe_workspace_drafts",
        sa.Column("procurement_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("tree", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_by_account_id", sa.Uuid(), nullable=False),
        sa.Column("created_by_name", sa.String(length=200), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("updated_by_account_id", sa.Uuid(), nullable=False),
        sa.Column("updated_by_name", sa.String(length=200), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("document_id", sa.Uuid(), nullable=True),
        sa.Column("prices", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_by_account_id", sa.Uuid(), nullable=True),
        sa.Column("finished_by_name", sa.String(length=200), nullable=True),
        sa.CheckConstraint(
            "status = 'DRAFT' OR (document_id IS NOT NULL AND prices IS NOT NULL "
            "AND finished_at IS NOT NULL AND finished_by_account_id IS NOT NULL)",
            name=op.f("ck_oe_workspace_drafts_done"),
        ),
        sa.CheckConstraint(
            "status IN ('DRAFT', 'DONE')", name=op.f("ck_oe_workspace_drafts_status")
        ),
        sa.CheckConstraint(
            "revision >= 1", name=op.f("ck_oe_workspace_drafts_revision")
        ),
        sa.ForeignKeyConstraint(
            ["created_by_account_id"],
            ["accounts.id"],
            name=op.f("fk_oe_workspace_drafts_created_by_account_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name=op.f("fk_oe_workspace_drafts_document_id_documents"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["finished_by_account_id"],
            ["accounts.id"],
            name=op.f("fk_oe_workspace_drafts_finished_by_account_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["procurement_id"],
            ["procurements.id"],
            name=op.f("fk_oe_workspace_drafts_procurement_id_procurements"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["updated_by_account_id"],
            ["accounts.id"],
            name=op.f("fk_oe_workspace_drafts_updated_by_account_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("procurement_id", name=op.f("pk_oe_workspace_drafts")),
    )


def downgrade() -> None:
    op.drop_table("oe_workspace_drafts")
