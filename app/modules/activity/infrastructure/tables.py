"""Aktivitas: what happened to which Pengadaan, by whom, and when."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

ACTIVITY_MODULES = ("PROCUREMENT", "HEA", "PRICE_DEVIATION", "BANK")


class ActivityRow(Base):
    """One entry of the team's Aktivitas. Rows are only ever added.

    `type` is not constrained here: a later module adds its kinds of event
    (uploaded, corrected, confirmed, evaluated, exported) in
    `app.modules.activity.application.models.ActivityType` without a migration.
    The actor's name is copied when the action happens, so it stays readable
    after the Akun becomes Nonaktif.
    """

    __tablename__ = "activities"
    __table_args__ = (
        CheckConstraint(
            "module IN (" + ", ".join(f"'{m}'" for m in ACTIVITY_MODULES) + ")",
            name="module",
        ),
        Index("ix_activities_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # clock_timestamp, not now(): entries of one transaction keep their order.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    procurement_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("procurements.id", ondelete="RESTRICT"), index=True
    )
    module: Mapped[str] = mapped_column(String(32))
    type: Mapped[str] = mapped_column(String(32))
    summary: Mapped[str] = mapped_column(Text)
    # The Hasil Evaluasi an entry opens; its table arrives with the HEA module.
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    actor_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    actor_name: Mapped[str] = mapped_column(String(200))
    # Free detail of one kind of event, such as the document or vendor it names.
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default="{}"
    )
