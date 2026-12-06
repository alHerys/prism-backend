"""Vectors of uraian for Acuan Mirip

The search for Acuan Mirip (DEC-031) keeps the vector an embedding model gave
each text it sent: an uraian of a Referensi Historis (DOCUMENT) or what an
Evaluator searched (QUERY), one row per model, task and text (by its SHA-256),
so the same text is never sent twice. Rows are made when an estimate first
needs them; nothing is filled here. No pgvector: scores are worked out in the
application.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-06 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "text_embeddings",
        sa.Column("model", sa.String(length=200), nullable=False),
        sa.Column("task", sa.String(length=16), nullable=False),
        sa.Column("text_sha256", sa.String(length=64), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("vector", postgresql.ARRAY(sa.Float()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "task IN ('DOCUMENT', 'QUERY')", name=op.f("ck_text_embeddings_task")
        ),
        sa.CheckConstraint(
            "text_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_text_embeddings_text_sha256"),
        ),
        sa.CheckConstraint(
            "cardinality(vector) > 0", name=op.f("ck_text_embeddings_vector")
        ),
        sa.PrimaryKeyConstraint(
            "model", "task", "text_sha256", name=op.f("pk_text_embeddings")
        ),
    )


def downgrade() -> None:
    op.drop_table("text_embeddings")
