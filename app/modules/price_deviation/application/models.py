"""Immutable reviewed state; extraction evidence never implies confirmation."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from ..contracts import WorkbookCandidates
from ..contracts.matching import MatchingCandidates
from ..domain.models import Category, EvaluationResult, SourceReference, ValidationIssue


class PDError(ValueError):
    def __init__(self, code: str, status: int = 422, issues=()):
        self.code, self.status, self.issues = code, status, tuple(issues)
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class SourceRun:
    run_id: str
    document_id: str
    sha256: str
    parser_version: str
    started_at: datetime
    completed_at: datetime
    candidates: WorkbookCandidates


@dataclass(frozen=True, slots=True)
class Selection:
    oe_document_id: str
    bid_document_id: str
    oe_group_id: str
    bid_group_id: str


@dataclass(frozen=True, slots=True)
class Notice:
    issue_id: str
    code: str
    pair_id: str | None
    selection_revision: int
    pair_revision: int | None
    run_ids: tuple[str, ...]
    sources: tuple[SourceReference, ...]


@dataclass(frozen=True, slots=True)
class PairRevision:
    revision: int
    oe_component_id: str
    bid_component_id: str
    category: Category
    oe_unit_price: Decimal | None
    bid_unit_price: Decimal | None
    saved_at: datetime
    oe_text: str | None
    bid_text: str | None


@dataclass(frozen=True, slots=True)
class PairConfirmation:
    pair_revision: int
    selection_revision: int
    selection: Selection
    run_ids: tuple[str, ...]
    source_hashes: tuple[str, ...]
    verified_issue_ids: tuple[str, ...]
    confirmed_at: datetime


@dataclass(frozen=True, slots=True)
class PairRecord:
    pair_id: str
    history: tuple[PairRevision, ...]
    notices: tuple[Notice, ...]
    confirmation: PairConfirmation | None = None
    confirmations: tuple[PairConfirmation, ...] = ()

    @property
    def current(self):
        return self.history[-1]


@dataclass(frozen=True, slots=True)
class ReviewVersion:
    runs: tuple[SourceRun, ...]
    revision: int
    selection_revision: int
    selection: Selection | None
    pairs: tuple[PairRecord, ...]
    notices: tuple[Notice, ...]
    verified_source_issue_ids: tuple[str, ...]
    saved_at: datetime


@dataclass(frozen=True, slots=True)
class CategoryCounts:
    category: Category
    pair_exclusions_count: int
    unpaired_oe_count: int
    unpaired_bid_count: int
    component_unresolved_count: int


@dataclass(frozen=True, slots=True)
class Exclusion:
    pair_id: str
    category: Category | None
    code: str
    issues: tuple[ValidationIssue, ...] = ()


@dataclass(frozen=True, slots=True)
class UnpairedEndpoint:
    component_id: str
    document_id: str
    category: Category
    endpoint: str


@dataclass(frozen=True, slots=True)
class EvaluationSnapshot:
    evaluation_id: str
    session_id: str
    session_revision: int
    selection_revision: int
    selection: Selection
    runs: tuple[SourceRun, ...]
    pairs: tuple[PairRecord, ...]
    source_notices: tuple[Notice, ...]
    verified_source_issue_ids: tuple[str, ...]
    result: EvaluationResult
    exclusions: tuple[Exclusion, ...]
    unpaired: tuple[UnpairedEndpoint, ...]
    counts: tuple[CategoryCounts, ...]
    pending_source_review_count: int
    status: str
    evaluated_at: datetime


@dataclass(frozen=True, slots=True)
class SessionRecord:
    session_id: str
    procurement_id: str
    vendor_id: str
    runs: tuple[SourceRun, ...]
    revision: int = 1
    selection_revision: int = 0
    selection: Selection | None = None
    matching: MatchingCandidates | None = None
    pairs: tuple[PairRecord, ...] = ()
    notices: tuple[Notice, ...] = ()
    verified_source_issue_ids: tuple[str, ...] = ()
    history: tuple[ReviewVersion, ...] = ()
    evaluations: tuple[EvaluationSnapshot, ...] = ()
