"""OE Historis and the Referensi Historis published from them.

An OE Historis belongs to no Pengadaan. Its file is kept like any original
file; the table the browser read from it is kept as read. Publishing writes
one reference per Item Pekerjaan that has a Satuan. Referensi Historis of an
OE Pengadaan are not stored here: they are read from the confirmed rows of the
current OE (`spreadsheet_rows`), so replacing or removing that OE changes them
with it.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.modules.procurement.domain.models import FUNGSI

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
    empty."""

    __tablename__ = "historical_references"
    __table_args__ = (
        UniqueConstraint(
            "document_id", "position", name="uq_historical_references_row"
        ),
        CheckConstraint("position >= 0", name="position"),
        CheckConstraint(
            "unit_price_material >= 0 AND unit_price_services >= 0",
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
    unit_price_material: Mapped[Decimal | None] = mapped_column(Numeric)
    unit_price_services: Mapped[Decimal | None] = mapped_column(Numeric)
    function_name: Mapped[str] = mapped_column(String(100))
    period: Mapped[str] = mapped_column(String(4))
    # Where the Item is printed: sheet and cell.
    location: Mapped[str] = mapped_column(String(400))
