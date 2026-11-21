"""Frozen, provider-independent workbook candidates; never confirmed input."""

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from ..domain.models import Category


class ValueStatus(StrEnum):
    NUMERIC = "NUMERIC"
    TEXT = "TEXT"
    AMBIGUOUS = "AMBIGUOUS"
    MISSING = "MISSING"
    EMPTY_CACHE = "EMPTY_CACHE"
    MISSING_CACHE = "MISSING_CACHE"
    TEXT_CACHE = "TEXT_CACHE"
    ERROR = "ERROR"
    BOOLEAN = "BOOLEAN"
    NONFINITE = "NONFINITE"
    INVALID = "INVALID"


@dataclass(frozen=True, slots=True)
class CellEvidence:
    document_id: str
    sheet_id: str
    sheet_name: str
    coordinate: str
    xml_type: str
    raw_lexeme: str | None
    text: str | None
    formula: str | None
    status: ValueStatus
    numeric_value: Decimal | None
    cache_freshness: str | None = None


@dataclass(frozen=True, slots=True)
class SheetCandidates:
    sheet_id: str
    sheet_name: str
    cells: tuple[CellEvidence, ...]
    merged_ranges: tuple[str, ...]
    layout_status: str


@dataclass(frozen=True, slots=True)
class PriceColumn:
    category: Category
    column: int
    header_evidence: tuple[CellEvidence, ...]


@dataclass(frozen=True, slots=True)
class PriceGroup:
    group_id: str
    sheet_id: str
    label: str
    columns: tuple[PriceColumn, ...]


@dataclass(frozen=True, slots=True)
class ItemComponentCandidate:
    candidate_id: str
    item_id: str
    document_id: str
    sheet_id: str
    row: int
    group_id: str
    category: Category
    code: CellEvidence | None
    description: CellEvidence
    quantity: CellEvidence | None
    unit: CellEvidence | None
    section_context: tuple[CellEvidence, ...]
    unit_price: CellEvidence
    review_status: str = field(default="UNCONFIRMED", init=False)


@dataclass(frozen=True, slots=True)
class RowNotice:
    sheet_id: str
    row: int
    role: str
    evidence: tuple[CellEvidence, ...]


@dataclass(frozen=True, slots=True)
class WorkbookCandidates:
    document_id: str
    sheets: tuple[SheetCandidates, ...]
    groups: tuple[PriceGroup, ...]
    components: tuple[ItemComponentCandidate, ...]
    notices: tuple[RowNotice, ...]
    review_status: str = field(default="UNCONFIRMED", init=False)


class WorkbookParser(Protocol):
    def parse(self, document_id: str, xlsx_bytes: bytes) -> WorkbookCandidates: ...


class WorkbookParseError(ValueError):
    """Technical failure, with no partial candidate return or source payload."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)
