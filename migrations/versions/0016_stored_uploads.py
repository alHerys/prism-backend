"""Stored uploads: files sent in parts and kept once, holding their readings

A stored upload is a file the browser sends in small parts; the server keeps
it whole once the last part is in, for later steps to name. A whole one holds
the spreadsheet readings of its file as documents, OE Historis and downloaded
Drive files do (migration 0013): the trigger functions now count it too, and
deleting or truncating stored uploads takes the readings no file holds any
more. An upload still receiving, or refused, holds none.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-04 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FORGET = "forget_spreadsheet_readings"
FORGET_UNHELD = "forget_unheld_spreadsheet_readings"
# What holds a reading, by the file's `sha256`, as (table, condition).
BEFORE = (
    ("documents", ""),
    ("historical_oe_documents", ""),
    ("drive_files", ""),
)
AFTER = (*BEFORE, ("stored_uploads", " AND status = 'COMPLETE'"))


def _unheld(holders, sha256: str) -> str:
    return "\n      AND ".join(
        f"NOT EXISTS (SELECT 1 FROM {table} WHERE sha256 = {sha256}{condition})"
        for table, condition in holders
    )


def _functions(holders) -> None:
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {FORGET}() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          DELETE FROM spreadsheet_readings
          WHERE sha256 = OLD.sha256
            AND {_unheld(holders, "OLD.sha256")};
          RETURN NULL;
        END;
        $$
        """
    )
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {FORGET_UNHELD}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          DELETE FROM spreadsheet_readings AS reading
          WHERE {_unheld(holders, "reading.sha256")};
          RETURN NULL;
        END;
        $$
        """
    )


def upgrade() -> None:
    op.create_table(
        "stored_uploads",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("byte_size", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("part_size", sa.Integer(), nullable=False),
        sa.Column("part_count", sa.Integer(), nullable=False),
        sa.Column("extension", sa.String(length=8), nullable=False),
        sa.Column("content_type", sa.String(length=100), nullable=True),
        sa.Column("storage_key", sa.String(length=300), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_status", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column(
            "touched_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('SPREADSHEET', 'PDF')", name=op.f("ck_stored_uploads_kind")
        ),
        sa.CheckConstraint(
            "status IN ('RECEIVING', 'COMPLETE', 'FAILED')",
            name=op.f("ck_stored_uploads_status"),
        ),
        sa.CheckConstraint("byte_size > 0", name=op.f("ck_stored_uploads_byte_size")),
        sa.CheckConstraint(
            "sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_stored_uploads_sha256")
        ),
        sa.CheckConstraint(
            "part_size > 0 AND part_count >= 1", name=op.f("ck_stored_uploads_parts")
        ),
        sa.CheckConstraint(
            "extension IN ('pdf', 'xlsx', 'xlsm', 'xls')",
            name=op.f("ck_stored_uploads_extension"),
        ),
        sa.CheckConstraint(
            "(status = 'COMPLETE') = (storage_key IS NOT NULL) "
            "AND (status = 'FAILED') = (error_code IS NOT NULL)",
            name=op.f("ck_stored_uploads_state"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("fk_stored_uploads_account_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_stored_uploads")),
        sa.UniqueConstraint("storage_key", name=op.f("uq_stored_uploads_storage_key")),
    )
    op.create_index(
        "ix_stored_uploads_account_id_sha256",
        "stored_uploads",
        ["account_id", "sha256"],
    )
    op.create_index("ix_stored_uploads_touched_at", "stored_uploads", ["touched_at"])
    op.create_table(
        "stored_upload_parts",
        sa.Column("upload_id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.CheckConstraint("number >= 1", name=op.f("ck_stored_upload_parts_number")),
        sa.ForeignKeyConstraint(
            ["upload_id"],
            ["stored_uploads.id"],
            name=op.f("fk_stored_upload_parts_upload_id_stored_uploads"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "upload_id", "number", name=op.f("pk_stored_upload_parts")
        ),
    )
    _functions(AFTER)
    # Only a whole upload held a reading; deleting another leaves the reading
    # to its own hours (§22.7).
    op.execute(
        "CREATE TRIGGER stored_uploads_forget_spreadsheet_readings "
        "AFTER DELETE ON stored_uploads FOR EACH ROW "
        f"WHEN (OLD.status = 'COMPLETE') EXECUTE FUNCTION {FORGET}()"
    )
    op.execute(
        "CREATE TRIGGER stored_uploads_truncate_forgets_spreadsheet_readings "
        "AFTER TRUNCATE ON stored_uploads FOR EACH STATEMENT "
        f"EXECUTE FUNCTION {FORGET_UNHELD}()"
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER stored_uploads_forget_spreadsheet_readings ON stored_uploads"
    )
    op.execute(
        "DROP TRIGGER stored_uploads_truncate_forgets_spreadsheet_readings "
        "ON stored_uploads"
    )
    _functions(BEFORE)
    op.drop_table("stored_upload_parts")
    op.drop_index("ix_stored_uploads_touched_at", table_name="stored_uploads")
    op.drop_index("ix_stored_uploads_account_id_sha256", table_name="stored_uploads")
    op.drop_table("stored_uploads")
