"""Immutable HEA input and result contracts; percentages are Decimal ratios."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum


class ReviewStatus(StrEnum):
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    CONFIRMED = "CONFIRMED"


class EvaluationStatus(StrEnum):
    COMPLETE = "COMPLETE"
    PARTIAL = "PARTIAL"
    NO_VALID_VENDORS = "NO_VALID_VENDORS"


@dataclass(frozen=True, slots=True)
class ValidatedFormA5:
    procurement_id: str
    vendor_id: str
    vendor_name: str
    source_document_id: str
    hpb: Decimal | None
    hpj: Decimal | None
    tkdn_barang: Decimal | None
    tkdn_jasa: Decimal | None
    knb: Decimal | None
    review_status: ReviewStatus


@dataclass(frozen=True, slots=True)
class ProcurementPreferences:
    procurement_id: str
    preferensi_barang: Decimal | None
    preferensi_jasa: Decimal | None
    confirmation_status: ReviewStatus


@dataclass(frozen=True, slots=True)
class CalculationPolicy:
    policy_id: str
    status: str
    min_tkdn_barang: Decimal
    min_tkdn_jasa: Decimal
    precision: int = 50
    display_rounding: str = "ROUND_HALF_UP"


SAMPLE_POLICY = CalculationPolicy(
    policy_id="hea-sample-v1",
    status="provisional",
    min_tkdn_barang=Decimal("0.25"),
    min_tkdn_jasa=Decimal("0.30"),
)


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    code: str
    field: str


class HEAValidationError(ValueError):
    """Structured issues without including confidential financial values."""

    def __init__(self, issues: tuple[ValidationIssue, ...]):
        self.issues = issues
        super().__init__("; ".join(f"{issue.field}: {issue.code}" for issue in issues))


@dataclass(frozen=True, slots=True)
class VendorCalculation:
    form: ValidatedFormA5
    preferences: ProcurementPreferences
    policy: CalculationPolicy
    kp_barang: Decimal
    kp_jasa: Decimal
    he_barang: Decimal
    he_jasa: Decimal
    he_gabungan: Decimal
    hea: Decimal
    hea_display: Decimal


@dataclass(frozen=True, slots=True)
class RankedVendor:
    calculation: VendorCalculation
    rank: int
    tied: bool


@dataclass(frozen=True, slots=True)
class ExcludedVendor:
    vendor_id: str
    issues: tuple[ValidationIssue, ...]


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    evaluation_id: str
    procurement_id: str
    preferences: ProcurementPreferences
    policy: CalculationPolicy
    status: EvaluationStatus
    leaderboard: tuple[RankedVendor, ...]
    excluded_vendors: tuple[ExcludedVendor, ...]
    issues: tuple[ValidationIssue, ...] = ()
