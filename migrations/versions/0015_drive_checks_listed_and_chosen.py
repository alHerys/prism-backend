"""Folder Pengadaan checks listed before files are chosen

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-03 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("drive_checks", sa.Column("items", postgresql.JSONB(), nullable=True))
    op.add_column(
        "drive_checks", sa.Column("reading", postgresql.JSONB(), nullable=True)
    )
    op.drop_constraint(op.f("ck_drive_checks_status"), "drive_checks", type_="check")
    op.create_check_constraint(
        op.f("ck_drive_checks_status"),
        "drive_checks",
        "status IN ('LISTED', 'RUNNING', 'READY', 'FAILED', 'CANCELLED')",
    )


def downgrade() -> None:
    op.execute(
        "UPDATE drive_checks SET status = 'CANCELLED' WHERE status IN ('LISTED')"
    )
    op.drop_constraint(op.f("ck_drive_checks_status"), "drive_checks", type_="check")
    op.create_check_constraint(
        op.f("ck_drive_checks_status"),
        "drive_checks",
        "status IN ('RUNNING', 'READY', 'FAILED', 'CANCELLED')",
    )
    op.drop_column("drive_checks", "reading")
    op.drop_column("drive_checks", "items")
