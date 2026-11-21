"""Exact classification followed by independent rounded reporting arithmetic."""

from collections.abc import Sequence
from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    Context,
    Decimal,
    DecimalException,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
    Rounded,
    Underflow,
    localcontext,
)

from .models import (
    DEMO_POLICY,
    CalculationPolicy,
    Category,
    CategorySummary,
    Classification,
    ComponentCalculation,
    EvaluationResult,
    EvaluationStatus,
    ExcludedComponent,
    MatchedComponent,
    PriceDeviationValidationError,
    ReviewStatus,
    SourceReference,
    ValidationIssue,
)


def _identity(value: object, field: str) -> list[ValidationIssue]:
    return (
        []
        if isinstance(value, str) and value.strip()
        else [ValidationIssue("REQUIRED_IDENTITY", field)]
    )


def _component_issues(component: MatchedComponent) -> list[ValidationIssue]:
    issues = []
    if not isinstance(component.review_status, ReviewStatus):
        issues.append(ValidationIssue("UNSUPPORTED_REVIEW_STATUS", "review_status"))
    elif component.review_status is not ReviewStatus.CONFIRMED:
        issues.append(ValidationIssue("CONFIRMATION_REQUIRED", "review_status"))
    if not isinstance(component.category, Category):
        issues.append(ValidationIssue("UNSUPPORTED_CATEGORY", "category"))
    for field in ("oe_source", "bid_source"):
        source = getattr(component, field)
        if not isinstance(source, SourceReference):
            issues.append(ValidationIssue("SOURCE_REQUIRED", field))
        else:
            issues += _identity(source.document_id, f"{field}.document_id")
            issues += _identity(source.locator, f"{field}.locator")
    # Unconfirmed candidates never enter numeric validation or arithmetic.
    if issues:
        return issues
    return list(
        validate_component_values(component.oe_unit_price, component.bid_unit_price)
    )


def validate_component_values(
    oe_unit_price, bid_unit_price
) -> tuple[ValidationIssue, ...]:
    """Validate prices without confirmation, source checks or arithmetic."""
    issues = []
    for field, value in (
        ("oe_unit_price", oe_unit_price),
        ("bid_unit_price", bid_unit_price),
    ):
        if value is None:
            issues.append(ValidationIssue("REQUIRED_FIELD_MISSING", field))
        elif not isinstance(value, Decimal):
            issues.append(ValidationIssue("DECIMAL_REQUIRED", field))
        elif not value.is_finite():
            issues.append(ValidationIssue("NONFINITE_VALUE", field))
        elif value.is_signed() and not value.is_zero():
            issues.append(ValidationIssue("NEGATIVE_PRICE_PROVISIONAL", field))
        elif field == "oe_unit_price" and value.is_zero():
            issues.append(ValidationIssue("ZERO_OE_PROVISIONAL", field))
    return tuple(issues)


def _context(precision: int, *, exact: bool = False) -> Context:
    traps = [InvalidOperation, DivisionByZero, Overflow, Underflow]
    if exact:
        traps += [Inexact, Rounded]
    return Context(
        prec=precision,
        rounding=DEMO_POLICY.reporting_rounding,
        Emin=MIN_EMIN,
        Emax=MAX_EMAX,
        clamp=0,
        flags=[],
        traps=traps,
    )


def _calculate(component: MatchedComponent) -> ComponentCalculation:
    oe, bid = component.oe_unit_price, component.bid_unit_price
    precision = max(len(oe.as_tuple().digits), len(bid.as_tuple().digits)) + 2
    with localcontext(_context(precision, exact=True)):
        timpang = Decimal(10) * bid > Decimal(11) * oe
    with localcontext(_context(DEMO_POLICY.reporting_precision)):
        ratio = bid / oe
        percentage = (bid * Decimal(100)) / oe
    return ComponentCalculation(
        component,
        Classification.TIMPANG if timpang else Classification.NOT_TIMPANG,
        ratio,
        percentage,
    )


def evaluate_components(
    evaluation_id: str,
    procurement_id: str,
    vendor_id: str,
    components: Sequence[MatchedComponent],
    policy: CalculationPolicy = DEMO_POLICY,
) -> EvaluationResult:
    """Evaluate confirmed pairs without matching, persistence, ranking or conversion."""
    snapshot = tuple(components)
    issues = []
    for field, value in (
        ("evaluation_id", evaluation_id),
        ("procurement_id", procurement_id),
        ("vendor_id", vendor_id),
    ):
        issues += _identity(value, field)
    if (
        not isinstance(policy, CalculationPolicy)
        or policy != DEMO_POLICY
        or type(policy.reporting_precision) is not int
        or any(
            type(getattr(policy, field)) is not str
            for field in (
                "policy_id",
                "status",
                "zero_oe",
                "negative_prices",
                "reporting_rounding",
            )
        )
    ):
        issues.append(ValidationIssue("UNSUPPORTED_POLICY", "policy"))
    seen_pairs, seen_items, seen_oe, seen_bid = set(), set(), set(), set()
    for index, component in enumerate(snapshot):
        prefix = f"components[{index}]"
        if not isinstance(component, MatchedComponent):
            issues.append(ValidationIssue("COMPONENT_REQUIRED", prefix))
            continue
        for field in (
            "pair_id",
            "procurement_id",
            "vendor_id",
            "item_id",
            "oe_item_id",
            "bid_item_id",
        ):
            issues += _identity(getattr(component, field), f"{prefix}.{field}")
        for field, expected in (
            ("procurement_id", procurement_id),
            ("vendor_id", vendor_id),
        ):
            if getattr(component, field) != expected:
                issues.append(ValidationIssue("IDENTITY_MISMATCH", f"{prefix}.{field}"))
        if isinstance(component.pair_id, str):
            if component.pair_id in seen_pairs:
                issues.append(ValidationIssue("DUPLICATE_PAIR", f"{prefix}.pair_id"))
            seen_pairs.add(component.pair_id)
        if isinstance(component.category, Category):
            for field, seen, code in (
                ("item_id", seen_items, "DUPLICATE_ITEM_CATEGORY"),
                ("oe_item_id", seen_oe, "REUSED_OE_COMPONENT"),
                ("bid_item_id", seen_bid, "REUSED_BID_COMPONENT"),
            ):
                identity = getattr(component, field)
                if isinstance(identity, str):
                    key = (component.category, identity)
                    if key in seen:
                        issues.append(ValidationIssue(code, f"{prefix}.{field}"))
                    seen.add(key)
    if issues:
        raise PriceDeviationValidationError(tuple(issues))
    calculated, excluded = [], []
    for component in snapshot:
        component_issues = _component_issues(component)
        if not component_issues:
            try:
                calculated.append(_calculate(component))
            except DecimalException, ValueError, OverflowError:
                component_issues = [
                    ValidationIssue("NUMERIC_CAPACITY_EXCEEDED", "calculation")
                ]
        if component_issues:
            excluded.append(
                ExcludedComponent(
                    component.pair_id,
                    component.category
                    if isinstance(component.category, Category)
                    else None,
                    tuple(component_issues),
                )
            )
    summaries = tuple(
        CategorySummary(
            category,
            sum(result.component.category is category for result in calculated),
            sum(
                result.component.category is category
                and result.classification is Classification.TIMPANG
                for result in calculated
            ),
            sum(
                result.component.category is category
                and result.classification is Classification.NOT_TIMPANG
                for result in calculated
            ),
            sum(result.category is category for result in excluded),
        )
        for category in Category
    )
    status = EvaluationStatus.NO_VALID_COMPONENTS
    if calculated:
        status = EvaluationStatus.PARTIAL if excluded else EvaluationStatus.COMPLETE
    return EvaluationResult(
        evaluation_id,
        procurement_id,
        vendor_id,
        snapshot,
        policy,
        status,
        tuple(calculated),
        tuple(excluded),
        summaries,
    )
