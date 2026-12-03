"""Folder Pengadaan files kept as .xlsm and .xls too

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-30 18:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_drive_files_extension"), "drive_files", type_="check")
    op.create_check_constraint(
        op.f("ck_drive_files_extension"),
        "drive_files",
        "extension IN ('pdf', 'xlsx', 'xlsm', 'xls')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_drive_files_extension"), "drive_files", type_="check")
    op.create_check_constraint(
        op.f("ck_drive_files_extension"),
        "drive_files",
        "extension IN ('pdf', 'xlsx')",
    )
