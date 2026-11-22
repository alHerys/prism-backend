"""Hasil Evaluasi Harga Timpang, one per Vendor and calculation.

A result is never changed after it is written: the OE and Rincian Penawaran
it was calculated from (document and review revision), the counts, and a
frozen `JSONB` copy of the rows, totals and lines left out. Every amount in
the copy is exact decimal text calculated with `Decimal`.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class PriceDeviationEvaluationRow(Base):
    __tablename__ = "price_deviation_evaluations"
    __table_args__ = (
        CheckConstraint("status IN ('COMPLETE', 'PARTIAL')", name="status"),
        CheckConstraint("oe_revision >= 1 AND offer_revision >= 1", name="revisions"),
        CheckConstraint(
            "classified >= 0 AND timpang >= 0 AND timpang <= classified "
            "AND unevaluated >= 0",
            name="counts",
        ),
        Index(
            "ix_price_deviation_evaluations_vendor_created",
            "procurement_id",
            "vendor_id",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    procurement_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("procurements.id", ondelete="RESTRICT")
    )
    vendor_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("vendors.id", ondelete="RESTRICT")
    )
    vendor_name: Mapped[str] = mapped_column(String(300))
    oe_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="RESTRICT")
    )
    oe_revision: Mapped[int] = mapped_column(Integer)
    offer_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="RESTRICT")
    )
    offer_revision: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    classified: Mapped[int] = mapped_column(Integer)
    timpang: Mapped[int] = mapped_column(Integer)
    unevaluated: Mapped[int] = mapped_column(Integer)
    inputs_fingerprint: Mapped[str] = mapped_column(String(64))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    created_by_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT")
    )
    created_by_name: Mapped[str] = mapped_column(String(200))
