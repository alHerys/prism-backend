"""Preferensi and Hasil Evaluasi HEA of a Pengadaan.

A Hasil Evaluasi is never changed after it is written: one summary row per
Vendor in `NUMERIC`, plus a frozen `JSONB` copy of everything it was computed
from (reviews, revisions, Preferensi, policy) and its results. Correcting a
Form A5 or the Preferensi later leaves it as it was.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

EVALUATION_STATUSES = ("COMPLETE", "PARTIAL")


class HEAPreferenceRow(Base):
    """The one Preferensi pair of a Pengadaan, shared by every Vendor.

    No row means nothing typed yet (revision 0). Typing other values raises
    `revision` and undoes a confirmation; there are no default values.
    """

    __tablename__ = "hea_preferences"
    __table_args__ = (
        CheckConstraint("revision >= 1", name="revision"),
        CheckConstraint(
            "preferensi_barang BETWEEN 0 AND 1 AND preferensi_jasa BETWEEN 0 AND 1",
            name="ratio",
        ),
        CheckConstraint(
            "NOT confirmed OR (confirmed_at IS NOT NULL AND "
            "confirmed_by_account_id IS NOT NULL)",
            name="confirmed",
        ),
    )

    procurement_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("procurements.id", ondelete="RESTRICT"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(Integer)
    preferensi_barang: Mapped[Decimal] = mapped_column(Numeric)
    preferensi_jasa: Mapped[Decimal] = mapped_column(Numeric)
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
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


class HEAEvaluationRow(Base):
    """One saved Hasil Evaluasi HEA; "Dihitung oleh" is copied from the session."""

    __tablename__ = "hea_evaluations"
    __table_args__ = (
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in EVALUATION_STATUSES) + ")",
            name="status",
        ),
        CheckConstraint("preference_revision >= 1", name="preference_revision"),
        Index(
            "ix_hea_evaluations_procurement_created",
            "procurement_id",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    procurement_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("procurements.id", ondelete="RESTRICT")
    )
    status: Mapped[str] = mapped_column(String(16))
    policy_id: Mapped[str] = mapped_column(String(64))
    preference_revision: Mapped[int] = mapped_column(Integer)
    preferensi_barang: Mapped[Decimal] = mapped_column(Numeric)
    preferensi_jasa: Mapped[Decimal] = mapped_column(Numeric)
    # sha256 of the inputs; the same inputs again do not make a new result.
    inputs_fingerprint: Mapped[str] = mapped_column(String(64))
    # Frozen copy: inputs (reviews, revisions, Preferensi, policy) and results.
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    created_by_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT")
    )
    created_by_name: Mapped[str] = mapped_column(String(200))


class HEAEvaluationVendorRow(Base):
    """One ranked Vendor of a Hasil Evaluasi, at full precision."""

    __tablename__ = "hea_evaluation_vendors"
    __table_args__ = (
        CheckConstraint("rank >= 1", name="rank"),
        CheckConstraint("position >= 0", name="position"),
    )

    evaluation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hea_evaluations.id", ondelete="RESTRICT"), primary_key=True
    )
    # Leaderboard order; equal HEA keep the order the inputs came in.
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    vendor_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("vendors.id", ondelete="RESTRICT"), index=True
    )
    vendor_name: Mapped[str] = mapped_column(String(300))
    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="RESTRICT"), index=True
    )
    document_revision: Mapped[int] = mapped_column(Integer)
    rank: Mapped[int] = mapped_column(Integer)
    tied: Mapped[bool] = mapped_column(Boolean)
    hpb: Mapped[Decimal] = mapped_column(Numeric)
    hpj: Mapped[Decimal] = mapped_column(Numeric)
    knb: Mapped[Decimal] = mapped_column(Numeric)
    tkdn_barang: Mapped[Decimal] = mapped_column(Numeric)
    tkdn_jasa: Mapped[Decimal] = mapped_column(Numeric)
    total: Mapped[Decimal] = mapped_column(Numeric)
    tkdn_gabungan: Mapped[Decimal | None] = mapped_column(Numeric)
    kp_barang: Mapped[Decimal] = mapped_column(Numeric)
    kp_jasa: Mapped[Decimal] = mapped_column(Numeric)
    he_barang: Mapped[Decimal] = mapped_column(Numeric)
    he_jasa: Mapped[Decimal] = mapped_column(Numeric)
    he_gabungan: Mapped[Decimal] = mapped_column(Numeric)
    hea: Mapped[Decimal] = mapped_column(Numeric)
    hea_display: Mapped[Decimal] = mapped_column(Numeric)
