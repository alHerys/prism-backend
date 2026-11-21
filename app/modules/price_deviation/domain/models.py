"""Immutable confirmed-component contracts and provisional demo policy."""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum


class ReviewStatus(StrEnum):
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    CONFIRMED = "CONFIRMED"


class Category(StrEnum):
    MATERIAL = "MATERIAL"
    SERVICE = "SERVICE"


class Classification(StrEnum):
    TIMPANG = "TIMPANG"
    NOT_TIMPANG = "NOT_TIMPANG"


class EvaluationStatus(StrEnum):
    COMPLETE = "COMPLETE"
    PARTIAL = "PARTIAL"
    NO_VALID_COMPONENTS = "NO_VALID_COMPONENTS"


@dataclass(frozen=True, slots=True)
class SourceReference:
    document_id: str
    locator: str


@dataclass(frozen=True, slots=True)
class MatchedComponent:
    pair_id: str
    procurement_id: str
    vendor_id: str
    item_id: str
    category: Category
    oe_item_id: str
    bid_item_id: str
    oe_source: SourceReference | None
    bid_source: SourceReference | None
    oe_unit_price: Decimal | None
    bid_unit_price: Decimal | None
    review_status: ReviewStatus


@dataclass(frozen=True, slots=True)
class CalculationPolicy:
    policy_id: str = "pd-demo-v1"
    status: str = "provisional"
    zero_oe: str = "excluded"
    negative_prices: str = "blocked"
    reporting_precision: int = 50
    reporting_rounding: str = ROUND_HALF_UP


DEMO_POLICY = CalculationPolicy()


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    code: str
    field: str


class PriceDeviationValidationError(ValueError):
    """Group rejection; messages never embed financial values."""

    def __init__(self, issues: tuple[ValidationIssue, ...]):
        self.issues = issues
        super().__init__("; ".join(f"{i.field}: {i.code}" for i in issues))


@dataclass(frozen=True, slots=True)
class ComponentCalculation:
    component: MatchedComponent
    classification: Classification
    ratio: Decimal
    percentage_against_oe: Decimal


@dataclass(frozen=True, slots=True)
class ExcludedComponent:
    pair_id: str
    category: Category | None
    issues: tuple[ValidationIssue, ...]


@dataclass(frozen=True, slots=True)
class CategorySummary:
    category: Category
    valid: int
    timpang: int
    not_timpang: int
    unresolved: int


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    evaluation_id: str
    procurement_id: str
    vendor_id: str
    components: tuple[MatchedComponent, ...]
    policy: CalculationPolicy
    status: EvaluationStatus
    calculated: tuple[ComponentCalculation, ...]
    excluded: tuple[ExcludedComponent, ...]
    summaries: tuple[CategorySummary, ...]
