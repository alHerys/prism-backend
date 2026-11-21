"""Pengadaan and their Vendor. Later modules hang documents, reviews,
preferences and results off these rows."""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

from ..domain.models import FUNGSI, PROCUREMENT_CATEGORIES


def _one_of(column: str, values: tuple[str, ...]) -> str:
    quoted = ", ".join("'" + value.replace("'", "''") + "'" for value in values)
    return f"{column} IN ({quoted})"


class ProcurementRow(Base):
    """A Pengadaan. Fungsi and Kategori cannot change after creation (DEC-024).

    `revision` rises with every change to the Pengadaan or its Vendor list;
    a command carrying an older revision is refused.
    """

    __tablename__ = "procurements"
    __table_args__ = (
        CheckConstraint(_one_of("function_name", FUNGSI), name="function_name"),
        CheckConstraint(_one_of("category", PROCUREMENT_CATEGORIES), name="category"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(300))
    number: Mapped[str] = mapped_column(String(100), unique=True)
    function_name: Mapped[str] = mapped_column(String(100))
    category: Mapped[str] = mapped_column(String(16))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class VendorRow(Base):
    """A Vendor of one Pengadaan. `name_key` makes names unique per Pengadaan
    without regard to case or surrounding spaces, as the frontend compares them."""

    __tablename__ = "vendors"
    __table_args__ = (UniqueConstraint("procurement_id", "name_key"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    procurement_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("procurements.id", ondelete="RESTRICT")
    )
    name: Mapped[str] = mapped_column(String(300))
    name_key: Mapped[str] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
