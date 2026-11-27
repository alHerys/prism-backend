"""Join the OE Workspace Draft and the Drive OE Historis revisions

Revision ID: 0012
Revises: 0011_oe_workspace_draft, 0011_drive_oe_historis
Create Date: 2026-11-28 12:00:00.000000
"""

from collections.abc import Sequence

revision: str = "0012"
down_revision: tuple[str, str] = ("0011_oe_workspace_draft", "0011_drive_oe_historis")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
