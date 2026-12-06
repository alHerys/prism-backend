"""OE Historis and the Referensi Historis published from them.

An OE Historis belongs to no Pengadaan. Its file is kept like any original
file; the table the browser read from it is kept as read. Publishing writes
one reference per Item Pekerjaan that has a Satuan. Referensi Historis of an
OE Pengadaan are not stored here: they are read from the confirmed rows of the
current OE (`spreadsheet_rows`), so replacing or removing that OE changes them
with it.

The search for Acuan Mirip (DEC-031) keeps the vector of each text it sent to
the embedder, so the same text is never sent twice.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, get_args

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.modules.procurement.domain.models import FUNGSI

from ..application.similar import Task

HISTORICAL_STATUSES = ("DRAFT", "CONFIRMED", "PUBLISHED")


def _fungsi_or_null(column: str) -> str:
    names = ", ".join("'" + name.replace("'", "''") + "'" for name in FUNGSI)
    return f"{column} IS NULL OR {column} IN ({names})"


class HistoricalOERow(Base):
    """One OE Historis: Draft, then Terkonfirmasi, then Dipublikasikan.
    Changing its Fungsi or periode makes it a Draft again and raises
    `revision`."""

    __tablename__ = "historical_oe_documents"
    __table_args__ = (
        CheckConstraint("revision >= 1", name="revision"),
        CheckConstraint("byte_size > 0", name="byte_size"),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="sha256"),
        CheckConstraint("item_count >= 0", name="item_count"),
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in HISTORICAL_STATUSES) + ")",
            name="status",
        ),
        CheckConstraint(_fungsi_or_null("function_name"), name="function_name"),
        CheckConstraint("period IS NULL OR period ~ '^[0-9]{4}$'", name="period"),
        CheckConstraint(
            "status = 'DRAFT' OR (confirmed_at IS NOT NULL AND "
            "confirmed_by_account_id IS NOT NULL)",
            name="confirmed",
        ),
        CheckConstraint(
            "status <> 'PUBLISHED' OR (function_name IS NOT NULL AND period IS NOT "
            "NULL AND published_at IS NOT NULL AND published_by_account_id IS NOT "
            "NULL)",
            name="published",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    # Metadata only; never used as a location.
    original_filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(100))
    byte_size: Mapped[int] = mapped_column(BigInteger)
    # The same contents are never taken twice ("Sudah ada").
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    storage_key: Mapped[str] = mapped_column(String(200), unique=True)
    # The table as the browser read it.
    sheet: Mapped[dict[str, Any]] = mapped_column(JSONB)
    sheet_name: Mapped[str] = mapped_column(String(300))
    warnings: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default="[]"
    )
    # Item Pekerjaan with a Satuan: the references a publication writes.
    item_count: Mapped[int] = mapped_column(Integer)
    function_name: Mapped[str | None] = mapped_column(String(100))
    period: Mapped[str | None] = mapped_column(String(4))
    status: Mapped[str] = mapped_column(String(16))
    revision: Mapped[int] = mapped_column(Integer)
    acknowledged: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    uploaded_by_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT")
    )
    uploaded_by_name: Mapped[str] = mapped_column(String(200))
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    updated_by_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT")
    )
    updated_by_name: Mapped[str] = mapped_column(String(200))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by_account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT")
    )
    confirmed_by_name: Mapped[str | None] = mapped_column(String(200))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_by_account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT")
    )
    published_by_name: Mapped[str | None] = mapped_column(String(200))


class HistoricalReferenceRow(Base):
    """One Referensi Historis of a published OE Historis, with the Fungsi and
    periode it was published with. Prices are NULL when the file leaves them
    empty. Copied from the table as read when published."""

    __tablename__ = "historical_references"
    __table_args__ = (
        UniqueConstraint(
            "document_id", "position", name="uq_historical_references_row"
        ),
        CheckConstraint("position >= 0", name="position"),
        CheckConstraint(
            "unit_price_material >= 0 AND unit_price_services >= 0 AND volume >= 0",
            name="nonnegative",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("historical_oe_documents.id", ondelete="CASCADE")
    )
    # Order in the table as read.
    position: Mapped[int] = mapped_column(Integer)
    description: Mapped[str] = mapped_column(Text)
    unit: Mapped[str] = mapped_column(String(1000), index=True)
    # In `unit`; NULL when the file leaves it empty.
    volume: Mapped[Decimal | None] = mapped_column(Numeric)
    # Kelompok induk: the uraian of the Item's parent row, NULL without one.
    # Shown with the reference, never matched.
    parent_group: Mapped[str | None] = mapped_column(Text)
    unit_price_material: Mapped[Decimal | None] = mapped_column(Numeric)
    unit_price_services: Mapped[Decimal | None] = mapped_column(Numeric)
    function_name: Mapped[str] = mapped_column(String(100))
    period: Mapped[str] = mapped_column(String(4))
    # Where the Item is printed: sheet and cell.
    location: Mapped[str] = mapped_column(String(400))


WORKSPACE_STATUSES = ("DRAFT", "DONE")


class OEWorkspaceDraftRow(Base):
    """The one OE Workspace of a Pengadaan: a Draft from the first work saved,
    Selesai once its OE became the OE Pengadaan. Whether that OE is still the
    current one is read from the documents, never kept here."""

    __tablename__ = "oe_workspace_drafts"
    __table_args__ = (
        CheckConstraint("revision >= 1", name="revision"),
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in WORKSPACE_STATUSES) + ")",
            name="status",
        ),
        CheckConstraint(
            "status = 'DRAFT' OR (document_id IS NOT NULL AND prices IS NOT NULL "
            "AND finished_at IS NOT NULL AND finished_by_account_id IS NOT NULL)",
            name="done",
        ),
    )

    procurement_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("procurements.id", ondelete="RESTRICT"), primary_key=True
    )
    status: Mapped[str] = mapped_column(String(16))
    # The page's OeNode[]: Kelompok and Item Pekerjaan with typed harga and
    # Pakai acuan mirip only.
    tree: Mapped[list[Any]] = mapped_column(JSONB)
    revision: Mapped[int] = mapped_column(Integer)
    created_by_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT")
    )
    created_by_name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    updated_by_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT")
    )
    updated_by_name: Mapped[str] = mapped_column(String(200))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    # Selesai: the OE Pengadaan it became, and the harga satuan of each Item
    # by id as it was finished.
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("documents.id", ondelete="RESTRICT")
    )
    prices: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_by_account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT")
    )
    finished_by_name: Mapped[str | None] = mapped_column(String(200))


EMBEDDING_TASKS: tuple[str, ...] = get_args(Task)


class TextEmbeddingRow(Base):
    """The vector of one text as an embedding model gave it: an uraian of a
    Referensi Historis (DOCUMENT) or what was searched (QUERY). Made when an
    estimate first needs it, never when an OE is published; the text is kept
    with its SHA-256, which finds it."""

    __tablename__ = "text_embeddings"
    __table_args__ = (
        CheckConstraint(
            "task IN (" + ", ".join(f"'{t}'" for t in EMBEDDING_TASKS) + ")",
            name="task",
        ),
        CheckConstraint("text_sha256 ~ '^[0-9a-f]{64}$'", name="text_sha256"),
        CheckConstraint("cardinality(vector) > 0", name="vector"),
    )

    model: Mapped[str] = mapped_column(String(200), primary_key=True)
    task: Mapped[str] = mapped_column(String(16), primary_key=True)
    text_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    vector: Mapped[list[float]] = mapped_column(ARRAY(Float))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
