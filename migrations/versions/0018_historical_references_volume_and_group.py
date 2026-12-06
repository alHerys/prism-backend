"""Referensi Historis keep their Volume and Kelompok induk

A Referensi Historis of an OE Historis now keeps the Volume of its Item and
its Kelompok induk: the uraian of the row directly above the Item in the
table as read (`parentId`), NULL without one or when that uraian is blank.
Both are copied when the OE Historis is published. References published
before are filled here from the table each OE Historis keeps as read: no AI,
no new upload.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-06 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "historical_references"
NONNEGATIVE = "ck_historical_references_nonnegative"
# A reference's `position` is the index of its Item in the table as read; its
# parent is the row named by `parentId`, always an earlier row of that table.
FILL = """
WITH read_rows AS (
  SELECT d.id AS document_id, r.line, r.ordinality - 1 AS position
  FROM historical_oe_documents AS d
  CROSS JOIN LATERAL jsonb_array_elements(d.sheet -> 'rows')
    WITH ORDINALITY AS r(line, ordinality)
  WHERE EXISTS (SELECT 1 FROM historical_references AS h WHERE h.document_id = d.id)
),
copied AS (
  SELECT
    item.document_id,
    item.position,
    CASE WHEN item.line -> 'volume' ->> 'state' = 'VALUE'
      THEN (item.line -> 'volume' ->> 'value')::numeric END AS volume,
    CASE WHEN parent.line ->> 'description' !~ '^[[:space:]]*$'
      THEN parent.line ->> 'description' END AS parent_group
  FROM read_rows AS item
  LEFT JOIN read_rows AS parent
    ON parent.document_id = item.document_id
    AND parent.line ->> 'id' = item.line ->> 'parentId'
)
UPDATE historical_references AS h
SET volume = copied.volume, parent_group = copied.parent_group
FROM copied
WHERE copied.document_id = h.document_id AND copied.position = h.position
"""


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("volume", sa.Numeric(), nullable=True))
    op.add_column(TABLE, sa.Column("parent_group", sa.Text(), nullable=True))
    op.drop_constraint(op.f(NONNEGATIVE), TABLE, type_="check")
    op.create_check_constraint(
        op.f(NONNEGATIVE),
        TABLE,
        "unit_price_material >= 0 AND unit_price_services >= 0 AND volume >= 0",
    )
    op.execute(FILL)


def downgrade() -> None:
    op.drop_constraint(op.f(NONNEGATIVE), TABLE, type_="check")
    op.create_check_constraint(
        op.f(NONNEGATIVE),
        TABLE,
        "unit_price_material >= 0 AND unit_price_services >= 0",
    )
    op.drop_column(TABLE, "parent_group")
    op.drop_column(TABLE, "volume")
