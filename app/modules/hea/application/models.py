"""Immutable runtime records. None of these records are public commands."""

from dataclasses import dataclass
from datetime import datetime

from ..contracts.commands import DocumentSelection
from ..contracts.diagnostics import ExtractionNote
from ..contracts.extraction import (
    ContractModel,
    DecimalString,
    FormA5ExtractionCandidate,
    FormA5Identity,
    SourceLocation,
)
from ..contracts.review import ProcurementPreferenceInput
from ..domain import EvaluationResult, EvaluationStatus, ReviewStatus, ValidationIssue


class DraftFormA5Values(ContractModel):
    hpb: DecimalString | None
    hpj: DecimalString | None
    tkdn_barang: DecimalString | None
    tkdn_jasa: DecimalString | None
    knb: DecimalString | None


@dataclass(frozen=True, slots=True)
class Procurement:
    procurement_id: str
    name: str


@dataclass(frozen=True, slots=True)
class Vendor:
    procurement_id: str
    vendor_id: str
    name: str


@dataclass(frozen=True, slots=True)
class ReviewNotice:
    issue_id: str
    code: str
    field: str
    source: SourceLocation | None = None


@dataclass(frozen=True, slots=True)
class FieldCorrection:
    field: str
    before: str | None
    after: str


@dataclass(frozen=True, slots=True)
class ReviewRevision:
    revision: int
    values: DraftFormA5Values
    created_at: datetime
    corrections: tuple[FieldCorrection, ...] = ()


@dataclass(frozen=True, slots=True)
class Confirmation:
    revision: int
    confirmed_at: datetime
    verified_issue_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ExtractionRun:
    run_id: str
    document_id: str
    source_sha256: str
    parser_version: str
    started_at: datetime
    completed_at: datetime
    notes: tuple[ExtractionNote, ...]
    candidate_revision: int = 1


@dataclass(frozen=True, slots=True)
class ReviewRecord:
    candidate: FormA5ExtractionCandidate
    revision: int
    values: DraftFormA5Values
    review_status: ReviewStatus
    notices: tuple[ReviewNotice, ...]
    history: tuple[ReviewRevision, ...]
    confirmations: tuple[Confirmation, ...] = ()
    verified_issue_ids: tuple[str, ...] = ()
    extraction_run: ExtractionRun | None = None


@dataclass(frozen=True, slots=True)
class PreferenceRevision:
    revision: int
    values: ProcurementPreferenceInput
    created_at: datetime


@dataclass(frozen=True, slots=True)
class PreferenceRecord:
    procurement_id: str
    revision: int = 0
    values: ProcurementPreferenceInput | None = None
    confirmation_status: ReviewStatus = ReviewStatus.REVIEW_REQUIRED
    history: tuple[PreferenceRevision, ...] = ()
    confirmations: tuple[Confirmation, ...] = ()


@dataclass(frozen=True, slots=True)
class EvaluationSnapshot:
    created_at: datetime
    documents: tuple[DocumentSelection, ...]
    preference_revision: int
    # Retain review evidence even for excluded documents.
    reviews: tuple[ReviewRecord, ...]
    result: EvaluationResult


@dataclass(frozen=True, slots=True)
class DocumentSummary:
    identity: FormA5Identity
    candidate_available: bool
    revision: int | None
    review_status: ReviewStatus | None


@dataclass(frozen=True, slots=True)
class EvaluationSummary:
    evaluation_id: str
    created_at: datetime
    status: EvaluationStatus


@dataclass(frozen=True, slots=True)
class ProcurementOverview:
    procurement: Procurement
    vendors: tuple[Vendor, ...]
    documents: tuple[DocumentSummary, ...]
    preferences: PreferenceRecord
    evaluations: tuple[EvaluationSummary, ...]


class HEAApplicationError(ValueError):
    """Safe structured errors; never embed raw documents or financial values."""

    def __init__(
        self,
        code: str,
        *,
        category: str = "validation",
        issues: tuple[ValidationIssue, ...] = (),
    ):
        self.code = code
        self.category = category
        self.issues = issues
        super().__init__(code)
