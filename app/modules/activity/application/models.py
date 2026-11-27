"""What the Aktivitas module records and hands out."""

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

ActivityModule = Literal["PROCUREMENT", "HEA", "PRICE_DEVIATION", "BANK"]
# Kinds of event. Later modules add theirs here (UPLOADED, CORRECTED,
# CONFIRMED, EVALUATED, EXPORTED, ...); the table needs no migration for it.
ActivityType = Literal[
    "CREATED",
    "VENDOR_ADDED",
    "UPLOADED",
    "CORRECTED",
    "CONFIRMED",
    "REMOVED",
    "EVALUATED",
    "EXPORTED",
    "PUBLISHED",
    "COMPLETED",
]


@dataclass(frozen=True)
class Actor:
    """Who did it (data-contracts §20.5), copied when it happened."""

    account_id: uuid.UUID
    name: str


@dataclass(frozen=True)
class Activity:
    id: uuid.UUID
    created_at: datetime
    procurement_id: uuid.UUID | None
    module: ActivityModule
    type: str
    summary: str
    snapshot_id: uuid.UUID | None
    actor: Actor
