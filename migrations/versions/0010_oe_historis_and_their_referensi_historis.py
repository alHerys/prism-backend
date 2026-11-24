"""OE Historis and their Referensi Historis

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-24 11:41:36.435210
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:

    op.create_table(
        "historical_oe_documents",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("original_filename", sa.String(length=255), nullable=False),
        sa.Column("content_type", sa.String(length=100), nullable=False),
        sa.Column("byte_size", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("storage_key", sa.String(length=200), nullable=False),
        sa.Column("sheet", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("sheet_name", sa.String(length=300), nullable=False),
        sa.Column(
            "warnings",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="[]",
            nullable=False,
        ),
        sa.Column("item_count", sa.Integer(), nullable=False),
        sa.Column("function_name", sa.String(length=100), nullable=True),
        sa.Column("period", sa.String(length=4), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("acknowledged", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("uploaded_by_account_id", sa.Uuid(), nullable=False),
        sa.Column("uploaded_by_name", sa.String(length=200), nullable=False),
        sa.Column(
            "uploaded_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("updated_by_account_id", sa.Uuid(), nullable=False),
        sa.Column("updated_by_name", sa.String(length=200), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_by_account_id", sa.Uuid(), nullable=True),
        sa.Column("confirmed_by_name", sa.String(length=200), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("published_by_account_id", sa.Uuid(), nullable=True),
        sa.Column("published_by_name", sa.String(length=200), nullable=True),
        sa.CheckConstraint(
            "function_name IS NULL OR function_name IN ("
            "'Region Manager Corporate Sales Kalimantan', "
            "'Retail Sales Kalimantan', "
            "'Supply & Distribution Kalimantan', "
            "'Aviation Kalimantan', "
            "'Sepinggan Group', "
            "'Distribution Reliability & Engineering Kalimantan', "
            "'HSSE Kalimantan', "
            "'Comm. & CSR Kalimantan', "
            "'Asset Operation Kalimantan', "
            "'Operational Risk Kalimantan', "
            "'Legal Counsel Kalimantan', "
            "'Human Capital Kalimantan', "
            "'Medical Kalimantan', "
            "'Finance Region Kalimantan', "
            "'IT Kalimantan')",
            name=op.f("ck_historical_oe_documents_function_name"),
        ),
        sa.CheckConstraint(
            "period IS NULL OR period ~ '^[0-9]{4}$'",
            name=op.f("ck_historical_oe_documents_period"),
        ),
        sa.CheckConstraint(
            "sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_historical_oe_documents_sha256")
        ),
        sa.CheckConstraint(
            "status <> 'PUBLISHED' OR (function_name IS NOT NULL AND period IS NOT "
            "NULL AND published_at IS NOT NULL AND published_by_account_id IS NOT "
            "NULL)",
            name=op.f("ck_historical_oe_documents_published"),
        ),
        sa.CheckConstraint(
            "status = 'DRAFT' OR (confirmed_at IS NOT NULL AND "
            "confirmed_by_account_id IS NOT NULL)",
            name=op.f("ck_historical_oe_documents_confirmed"),
        ),
        sa.CheckConstraint(
            "status IN ('DRAFT', 'CONFIRMED', 'PUBLISHED')",
            name=op.f("ck_historical_oe_documents_status"),
        ),
        sa.CheckConstraint(
            "byte_size > 0", name=op.f("ck_historical_oe_documents_byte_size")
        ),
        sa.CheckConstraint(
            "item_count >= 0", name=op.f("ck_historical_oe_documents_item_count")
        ),
        sa.CheckConstraint(
            "revision >= 1", name=op.f("ck_historical_oe_documents_revision")
        ),
        sa.ForeignKeyConstraint(
            ["confirmed_by_account_id"],
            ["accounts.id"],
            name=op.f("fk_historical_oe_documents_confirmed_by_account_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["published_by_account_id"],
            ["accounts.id"],
            name=op.f("fk_historical_oe_documents_published_by_account_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["updated_by_account_id"],
            ["accounts.id"],
            name=op.f("fk_historical_oe_documents_updated_by_account_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["uploaded_by_account_id"],
            ["accounts.id"],
            name=op.f("fk_historical_oe_documents_uploaded_by_account_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_historical_oe_documents")),
        sa.UniqueConstraint("sha256", name=op.f("uq_historical_oe_documents_sha256")),
        sa.UniqueConstraint(
            "storage_key", name=op.f("uq_historical_oe_documents_storage_key")
        ),
    )
    op.create_table(
        "historical_references",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("unit", sa.String(length=1000), nullable=False),
        sa.Column("unit_price_material", sa.Numeric(), nullable=True),
        sa.Column("unit_price_services", sa.Numeric(), nullable=True),
        sa.Column("function_name", sa.String(length=100), nullable=False),
        sa.Column("period", sa.String(length=4), nullable=False),
        sa.Column("location", sa.String(length=400), nullable=False),
        sa.CheckConstraint(
            "position >= 0", name=op.f("ck_historical_references_position")
        ),
        sa.CheckConstraint(
            "unit_price_material >= 0 AND unit_price_services >= 0",
            name=op.f("ck_historical_references_nonnegative"),
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["historical_oe_documents.id"],
            name=op.f("fk_historical_references_document_id_historical_oe_documents"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_historical_references")),
        sa.UniqueConstraint(
            "document_id", "position", name="uq_historical_references_row"
        ),
    )
    op.create_index(
        op.f("ix_historical_references_unit"),
        "historical_references",
        ["unit"],
        unique=False,
    )


def downgrade() -> None:

    op.drop_index(
        op.f("ix_historical_references_unit"), table_name="historical_references"
    )
    op.drop_table("historical_references")
    op.drop_table("historical_oe_documents")
