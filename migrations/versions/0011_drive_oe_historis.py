"""Folder checks of OE Historis: no Pengadaan, no link

Revision ID: 0011_drive_oe_historis
Revises: 0010
Create Date: 2026-11-28 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_drive_oe_historis"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "drive_checks", "procurement_id", existing_type=sa.Uuid(), nullable=True
    )
    op.alter_column(
        "drive_checks", "link", existing_type=sa.String(length=2000), nullable=True
    )
    op.create_check_constraint(
        op.f("ck_drive_checks_scope"),
        "drive_checks",
        "(procurement_id IS NULL) = (link IS NULL) AND "
        "(procurement_id IS NOT NULL OR since_take_id IS NULL)",
    )
    op.alter_column(
        "drive_files", "procurement_id", existing_type=sa.Uuid(), nullable=True
    )


def downgrade() -> None:
    # Checks and files of OE Historis have no Pengadaan to go back to.
    op.execute("DELETE FROM drive_files WHERE procurement_id IS NULL")
    op.execute("DELETE FROM drive_checks WHERE procurement_id IS NULL")
    op.alter_column(
        "drive_files", "procurement_id", existing_type=sa.Uuid(), nullable=False
    )
    op.drop_constraint(op.f("ck_drive_checks_scope"), "drive_checks", type_="check")
    op.alter_column(
        "drive_checks", "link", existing_type=sa.String(length=2000), nullable=False
    )
    op.alter_column(
        "drive_checks", "procurement_id", existing_type=sa.Uuid(), nullable=False
    )
