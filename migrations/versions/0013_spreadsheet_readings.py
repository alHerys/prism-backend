"""Spreadsheet readings kept by file, model and reader version

A reading is document data. Whatever deletes the last document, OE Historis
or downloaded Drive file holding the same file (the app discarding an upload,
or Pertamina data deleted by hand), its readings go in the same transaction,
by the triggers below; a TRUNCATE of one of those tables takes every reading
no file holds any more.

Revision ID: 0013
Revises: 0012
Create Date: 2026-11-30 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Tables that hold files a reading can be of, by their `sha256`.
HOLDERS = ("documents", "historical_oe_documents", "drive_files")
FORGET = "forget_spreadsheet_readings"
FORGET_UNHELD = "forget_unheld_spreadsheet_readings"


def _unheld(sha256: str) -> str:
    return "\n      AND ".join(
        f"NOT EXISTS (SELECT 1 FROM {table} WHERE sha256 = {sha256})"
        for table in HOLDERS
    )


def upgrade() -> None:
    op.create_table(
        "spreadsheet_readings",
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=200), nullable=False),
        sa.Column("reader_version", sa.Integer(), nullable=False),
        sa.Column("answer", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "reader_version >= 1", name=op.f("ck_spreadsheet_readings_reader_version")
        ),
        sa.CheckConstraint(
            "sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_spreadsheet_readings_sha256")
        ),
        sa.PrimaryKeyConstraint(
            "sha256", "model", "reader_version", name=op.f("pk_spreadsheet_readings")
        ),
    )
    # Row triggers fire once the statement is done, so deleting every document
    # of a Pengadaan at once sees none of them left.
    op.execute(
        f"""
        CREATE FUNCTION {FORGET}() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          DELETE FROM spreadsheet_readings
          WHERE sha256 = OLD.sha256
            AND {_unheld("OLD.sha256")};
          RETURN NULL;
        END;
        $$
        """
    )
    op.execute(
        f"""
        CREATE FUNCTION {FORGET_UNHELD}() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          DELETE FROM spreadsheet_readings AS reading
          WHERE {_unheld("reading.sha256")};
          RETURN NULL;
        END;
        $$
        """
    )
    for table in HOLDERS:
        op.execute(
            f"CREATE TRIGGER {table}_forget_spreadsheet_readings "
            f"AFTER DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION {FORGET}()"
        )
        op.execute(
            f"CREATE TRIGGER {table}_truncate_forgets_spreadsheet_readings "
            f"AFTER TRUNCATE ON {table} FOR EACH STATEMENT "
            f"EXECUTE FUNCTION {FORGET_UNHELD}()"
        )


def downgrade() -> None:
    for table in HOLDERS:
        op.execute(f"DROP TRIGGER {table}_forget_spreadsheet_readings ON {table}")
        op.execute(
            f"DROP TRIGGER {table}_truncate_forgets_spreadsheet_readings ON {table}"
        )
    op.execute(f"DROP FUNCTION {FORGET}()")
    op.execute(f"DROP FUNCTION {FORGET_UNHELD}()")
    op.drop_table("spreadsheet_readings")
