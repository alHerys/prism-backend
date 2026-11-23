"""What the Pengadaan module hands to the API and to other modules."""

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from app.modules.activity.application.models import Activity

ProcurementErrorCode = Literal[
    "PROCUREMENT_NOT_FOUND",
    "VENDOR_NOT_FOUND",
    "FIELD_REQUIRED",
    "FUNGSI_UNKNOWN",
    "CATEGORY_REQUIRED",
    "DUPLICATE_NUMBER",
    "DUPLICATE_VENDOR",
]


@dataclass(frozen=True)
class Vendor:
    id: uuid.UUID
    procurement_id: uuid.UUID
    name: str
    created_at: datetime


@dataclass(frozen=True)
class Procurement:
    id: uuid.UUID
    name: str
    number: str
    function_name: str
    category: str
    revision: int
    created_at: datetime
    vendors: tuple[Vendor, ...] = ()


@dataclass(frozen=True)
class ProcurementDetail:
    procurement: Procurement
    activities: tuple[Activity, ...]


@dataclass(frozen=True)
class NewProcurement:
    """What the Evaluator types; the server numbers the Pengadaan."""

    name: str
    function_name: str
    category: str | None


@dataclass(frozen=True)
class ProcurementIssue:
    code: str
    field: str


class ProcurementError(Exception):
    """A Pengadaan command was refused; the API answers with `code` and `issues`."""

    def __init__(
        self, code: ProcurementErrorCode, issues: tuple[ProcurementIssue, ...] = ()
    ) -> None:
        super().__init__(code)
        self.code = code
        self.issues = issues

    @property
    def status(self) -> int:
        if self.code in ("PROCUREMENT_NOT_FOUND", "VENDOR_NOT_FOUND"):
            return 404
        if self.code.startswith("DUPLICATE_"):
            return 409
        return 422
