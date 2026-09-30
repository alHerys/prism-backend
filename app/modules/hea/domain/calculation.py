"""Pure deterministic calculations on explicitly confirmed input only."""

from collections import Counter
from collections.abc import Sequence
from decimal import (
    ROUND_HALF_UP,
    Context,
    Decimal,
    DecimalException,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    Underflow,
    localcontext,
)

from .models import (
    SAMPLE_POLICY,
    CalculationPolicy,
    EvaluationResult,
    EvaluationStatus,
    ExcludedVendor,
    HEAValidationError,
    ProcurementPreferences,
    RankedVendor,
    ReviewStatus,
    ValidatedFormA5,
    ValidationIssue,
    VendorCalculation,
)


def _text_issue(value: object, field: str) -> list[ValidationIssue]:
    if not isinstance(value, str) or not value.strip():
        return [ValidationIssue("REQUIRED_IDENTITY", field)]
    return []


def _number_issue(
    value: object, field: str, *, ratio: bool = False
) -> list[ValidationIssue]:
    if value is None:
        return [ValidationIssue("REQUIRED_FIELD_MISSING", field)]
    if not isinstance(value, Decimal):
        return [ValidationIssue("DECIMAL_REQUIRED", field)]
    if not value.is_finite():
        return [ValidationIssue("NONFINITE_VALUE", field)]
    if value < 0:
        code = "RATIO_OUT_OF_RANGE" if ratio else "NEGATIVE_AMOUNT_PROVISIONAL"
        return [ValidationIssue(code, field)]
    if ratio and value > 1:
        return [ValidationIssue("RATIO_OUT_OF_RANGE", field)]
    return []


def _raise_issues(issues: list[ValidationIssue]) -> None:
    if issues:
        raise HEAValidationError(tuple(issues))


def _preference_number_issues(
    preferences: ProcurementPreferences,
) -> list[ValidationIssue]:
    issues = []
    for field in ("preferensi_barang", "preferensi_jasa"):
        issues += _number_issue(
            getattr(preferences, field), f"preferences.{field}", ratio=True
        )
    return issues


def validate_preference_values(preferences: ProcurementPreferences) -> None:
    """Validate values before confirmation, without calculating or changing state."""
    _raise_issues(
        _text_issue(preferences.procurement_id, "preferences.procurement_id")
        + _preference_number_issues(preferences)
    )


def _form_identity_issues(form: ValidatedFormA5) -> list[ValidationIssue]:
    issues = []
    for field in ("procurement_id", "vendor_id", "vendor_name", "source_document_id"):
        issues += _text_issue(getattr(form, field), field)
    return issues


def _form_number_issues(form: ValidatedFormA5) -> list[ValidationIssue]:
    issues = []
    for field in ("hpb", "hpj", "knb", "tkdn_barang", "tkdn_jasa"):
        issues += _number_issue(
            getattr(form, field), field, ratio=field.startswith("tkdn_")
        )
    return issues


def validate_form_values(form: ValidatedFormA5) -> None:
    """Validate identity and values independently of the confirmation gate."""
    _raise_issues(_form_identity_issues(form) + _form_number_issues(form))


def _validate_shared(
    procurement_id: str,
    preferences: ProcurementPreferences,
    policy: CalculationPolicy,
) -> None:
    issues = _text_issue(procurement_id, "procurement_id")
    issues += _text_issue(preferences.procurement_id, "preferences.procurement_id")
    if preferences.procurement_id != procurement_id:
        issues.append(ValidationIssue("PROCUREMENT_MISMATCH", "preferences"))
    if preferences.confirmation_status != ReviewStatus.CONFIRMED:
        issues.append(ValidationIssue("CONFIRMATION_REQUIRED", "preferences"))
    issues += _preference_number_issues(preferences)
    issues += _text_issue(policy.policy_id, "policy.policy_id")
    issues += _text_issue(policy.status, "policy.status")
    for field in ("min_tkdn_barang", "min_tkdn_jasa"):
        issues += _number_issue(getattr(policy, field), f"policy.{field}", ratio=True)
    if type(policy.precision) is not int or policy.precision != 50:
        issues.append(ValidationIssue("UNSUPPORTED_PRECISION", "policy.precision"))
    if policy.display_rounding != ROUND_HALF_UP:
        issues.append(
            ValidationIssue("UNSUPPORTED_ROUNDING", "policy.display_rounding")
        )
    _raise_issues(issues)


def _validate_form(form: ValidatedFormA5) -> None:
    issues = _form_identity_issues(form)
    if form.review_status != ReviewStatus.CONFIRMED:
        issues.append(ValidationIssue("CONFIRMATION_REQUIRED", "review_status"))
    issues += _form_number_issues(form)
    _raise_issues(issues)


def calculate_vendor(
    form: ValidatedFormA5,
    preferences: ProcurementPreferences,
    policy: CalculationPolicy = SAMPLE_POLICY,
) -> VendorCalculation:
    """Reject invalid/unconfirmed input, return an immutable calculation snapshot."""
    _validate_shared(form.procurement_id, preferences, policy)
    _validate_form(form)
    # A new Context (not a copy of the caller's) isolates rounding, limits and traps.
    try:
        with localcontext(
            Context(
                prec=policy.precision,
                rounding=ROUND_HALF_UP,
                Emin=-999999,
                Emax=999999,
                capitals=1,
                clamp=0,
                flags=[],
                traps=[InvalidOperation, DivisionByZero, Overflow, Underflow],
            )
        ):
            kp_barang = (
                form.tkdn_barang * preferences.preferensi_barang
                if form.tkdn_barang >= policy.min_tkdn_barang
                else Decimal(0)
            )
            kp_jasa = (
                form.tkdn_jasa * preferences.preferensi_jasa
                if form.tkdn_jasa >= policy.min_tkdn_jasa
                else Decimal(0)
            )
            he_barang = form.hpb / (1 + kp_barang)
            he_jasa = form.hpj / (1 + kp_jasa)
            he_gabungan = he_barang + he_jasa
            hea = he_gabungan + form.knb
            hea_display = hea.quantize(Decimal(1), rounding=ROUND_HALF_UP)
    except DecimalException as exc:
        raise HEAValidationError(
            (ValidationIssue("NUMERIC_CAPACITY_EXCEEDED", "calculation"),)
        ) from exc
    return VendorCalculation(
        form,
        preferences,
        policy,
        kp_barang,
        kp_jasa,
        he_barang,
        he_jasa,
        he_gabungan,
        hea,
        hea_display,
    )


def evaluate_vendors(
    evaluation_id: str,
    procurement_id: str,
    vendors: Sequence[ValidatedFormA5],
    preferences: ProcurementPreferences,
    policy: CalculationPolicy = SAMPLE_POLICY,
) -> EvaluationResult:
    """Rank valid vendors; group identity errors reject the entire evaluation.

    The caller supplies a distinct evaluation_id for every new saved evaluation.
    This domain function performs no persistence or review-state transitions.
    """
    _raise_issues(_text_issue(evaluation_id, "evaluation_id"))
    _validate_shared(procurement_id, preferences, policy)
    forms = tuple(vendors)
    group_issues = []
    seen = set()
    for index, form in enumerate(forms):
        if form.procurement_id != procurement_id:
            group_issues.append(
                ValidationIssue("PROCUREMENT_MISMATCH", f"vendors[{index}]")
            )
        # Missing/invalid vendor identities are reported as vendor validation errors.
        if isinstance(form.vendor_id, str) and form.vendor_id.strip():
            if form.vendor_id in seen:
                group_issues.append(
                    ValidationIssue("DUPLICATE_VENDOR", f"vendors[{index}].vendor_id")
                )
            seen.add(form.vendor_id)
    _raise_issues(group_issues)
    calculations = []
    excluded = []
    for form in forms:
        try:
            calculations.append(calculate_vendor(form, preferences, policy))
        except HEAValidationError as exc:
            excluded.append(ExcludedVendor(form.vendor_id, exc.issues))
    calculations.sort(key=lambda result: result.hea)
    counts = Counter(result.hea for result in calculations)
    leaderboard = []
    rank = 0
    previous = None
    for position, result in enumerate(calculations, start=1):
        if result.hea != previous:
            rank = position
        leaderboard.append(RankedVendor(result, rank, counts[result.hea] > 1))
        previous = result.hea
    if not leaderboard:
        status = EvaluationStatus.NO_VALID_VENDORS
    else:
        status = EvaluationStatus.PARTIAL if excluded else EvaluationStatus.COMPLETE
    return EvaluationResult(
        evaluation_id=evaluation_id,
        procurement_id=procurement_id,
        preferences=preferences,
        policy=policy,
        status=status,
        leaderboard=tuple(leaderboard),
        excluded_vendors=tuple(excluded),
        issues=(ValidationIssue("NO_VALID_VENDORS", "vendors"),)
        if not leaderboard
        else (),
    )
