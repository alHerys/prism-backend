"""Independent synthetic examples only; no confidential reference fixtures."""

from dataclasses import FrozenInstanceError, replace
from decimal import ROUND_DOWN, Decimal, Inexact, localcontext

import pytest

from app.modules.hea.domain import (
    SAMPLE_POLICY,
    EvaluationStatus,
    HEAValidationError,
    ProcurementPreferences,
    ReviewStatus,
    ValidatedFormA5,
    calculate_vendor,
    evaluate_vendors,
)

D = Decimal
CONFIRMED = ReviewStatus.CONFIRMED


@pytest.fixture
def form():
    return ValidatedFormA5(
        "proc-1",
        "vendor-a",
        "Synthetic Alpha",
        "doc-a",
        D("120"),
        D("210"),
        D("0.5"),
        D("0.5"),
        D("7"),
        CONFIRMED,
    )


@pytest.fixture
def preferences():
    return ProcurementPreferences("proc-1", D("0.4"), D("0.1"), CONFIRMED)


def codes(exc):
    return {issue.code for issue in exc.value.issues}


def test_exact_formula_and_traceability(form, preferences):
    result = calculate_vendor(form, preferences)
    assert (result.kp_barang, result.kp_jasa) == (D("0.20"), D("0.05"))
    assert (result.he_barang, result.he_jasa) == (D("100"), D("200"))
    assert (result.he_gabungan, result.hea, result.hea_display) == (
        D("300"),
        D("307"),
        D("307"),
    )
    assert result.form == form
    assert result.preferences == preferences
    assert result.policy == SAMPLE_POLICY
    assert result.policy.status == "provisional"
    assert result.policy.precision == 50


@pytest.mark.parametrize(
    "field,threshold",
    [
        ("tkdn_barang", D("0.25")),
        ("tkdn_jasa", D("0.30")),
    ],
)
@pytest.mark.parametrize("offset", [D("-0.0001"), D("0"), D("0.0001")])
def test_thresholds(form, preferences, field, threshold, offset):
    result = calculate_vendor(replace(form, **{field: threshold + offset}), preferences)
    kind = field.removeprefix("tkdn_")
    expected = (
        (threshold + offset) * getattr(preferences, f"preferensi_{kind}")
        if offset >= 0
        else D(0)
    )
    assert getattr(result, f"kp_{kind}") == expected


def test_zero_preferences_and_zero_amounts(form, preferences):
    prefs = replace(preferences, preferensi_barang=D(0), preferensi_jasa=D(0))
    assert calculate_vendor(form, prefs).hea == D("337")
    empty = replace(form, hpb=D(0), hpj=D(0), knb=D(0))
    assert calculate_vendor(empty, prefs).hea == D(0)


@pytest.mark.parametrize(
    "value,code",
    [
        (None, "REQUIRED_FIELD_MISSING"),
        (0.5, "DECIMAL_REQUIRED"),
        (1, "DECIMAL_REQUIRED"),
        (True, "DECIMAL_REQUIRED"),
        ("0.5", "DECIMAL_REQUIRED"),
        (D("NaN"), "NONFINITE_VALUE"),
        (D("sNaN"), "NONFINITE_VALUE"),
        (D("Infinity"), "NONFINITE_VALUE"),
        (D("-Infinity"), "NONFINITE_VALUE"),
        (D("-1"), "NEGATIVE_AMOUNT_PROVISIONAL"),
    ],
)
@pytest.mark.parametrize("field", ["hpb", "hpj", "knb"])
def test_invalid_money(form, preferences, field, value, code):
    with pytest.raises(HEAValidationError) as exc:
        calculate_vendor(replace(form, **{field: value}), preferences)
    assert code in codes(exc)
    assert exc.value.issues[0].field == field


@pytest.mark.parametrize(
    "value,code",
    [
        (None, "REQUIRED_FIELD_MISSING"),
        (0.5, "DECIMAL_REQUIRED"),
        (D("NaN"), "NONFINITE_VALUE"),
        (D("Infinity"), "NONFINITE_VALUE"),
        (D("-0.01"), "RATIO_OUT_OF_RANGE"),
        (D("1.01"), "RATIO_OUT_OF_RANGE"),
    ],
)
@pytest.mark.parametrize(
    "field",
    [
        "tkdn_barang",
        "tkdn_jasa",
        "preferensi_barang",
        "preferensi_jasa",
    ],
)
def test_invalid_ratios(form, preferences, field, value, code):
    if field.startswith("tkdn"):
        form = replace(form, **{field: value})
    else:
        preferences = replace(preferences, **{field: value})
    with pytest.raises(HEAValidationError) as exc:
        calculate_vendor(form, preferences)
    assert code in codes(exc)


@pytest.mark.parametrize("value", [D(0), D(1)])
def test_ratio_endpoints(form, preferences, value):
    result = calculate_vendor(
        replace(form, tkdn_barang=value, tkdn_jasa=value),
        replace(preferences, preferensi_barang=value, preferensi_jasa=value),
    )
    assert result.kp_barang == value
    assert result.kp_jasa == value


@pytest.mark.parametrize("target", ["form", "preferences"])
def test_confirmation_required(form, preferences, target):
    if target == "form":
        form = replace(form, review_status=ReviewStatus.REVIEW_REQUIRED)
    else:
        preferences = replace(
            preferences, confirmation_status=ReviewStatus.REVIEW_REQUIRED
        )
    with pytest.raises(HEAValidationError) as exc:
        calculate_vendor(form, preferences)
    assert "CONFIRMATION_REQUIRED" in codes(exc)


@pytest.mark.parametrize(
    "field",
    [
        "procurement_id",
        "vendor_id",
        "vendor_name",
        "source_document_id",
    ],
)
def test_required_identity(form, preferences, field):
    with pytest.raises(HEAValidationError) as exc:
        calculate_vendor(replace(form, **{field: " "}), preferences)
    assert "REQUIRED_IDENTITY" in codes(exc)


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"policy_id": ""}, "REQUIRED_IDENTITY"),
        ({"status": ""}, "REQUIRED_IDENTITY"),
        ({"min_tkdn_barang": D("1.1")}, "RATIO_OUT_OF_RANGE"),
        ({"min_tkdn_jasa": D("-1")}, "RATIO_OUT_OF_RANGE"),
        ({"min_tkdn_barang": 0.25}, "DECIMAL_REQUIRED"),
        ({"min_tkdn_jasa": D("NaN")}, "NONFINITE_VALUE"),
        ({"precision": 28}, "UNSUPPORTED_PRECISION"),
        ({"display_rounding": ROUND_DOWN}, "UNSUPPORTED_ROUNDING"),
    ],
)
def test_invalid_policy_blocks_entire_group(form, preferences, changes, code):
    with pytest.raises(HEAValidationError) as exc:
        evaluate_vendors(
            "run-1", "proc-1", [form], preferences, replace(SAMPLE_POLICY, **changes)
        )
    assert code in codes(exc)


def test_invalid_preferences_block_even_empty_group(preferences):
    with pytest.raises(HEAValidationError):
        evaluate_vendors(
            "run-1", "proc-1", [], replace(preferences, preferensi_barang=None)
        )


@pytest.mark.parametrize("target", ["vendor", "preferences", "duplicate"])
def test_group_identity_errors(form, preferences, target):
    forms = [form]
    if target == "vendor":
        forms.append(replace(form, vendor_id="vendor-b", procurement_id="other"))
    elif target == "preferences":
        preferences = replace(preferences, procurement_id="other")
    else:
        forms.append(form)
    with pytest.raises(HEAValidationError) as exc:
        evaluate_vendors("run-1", "proc-1", forms, preferences)
    expected = "DUPLICATE_VENDOR" if target == "duplicate" else "PROCUREMENT_MISMATCH"
    assert expected in codes(exc)


def test_invalid_evaluation_identity(form, preferences):
    with pytest.raises(HEAValidationError):
        evaluate_vendors("", "proc-1", [form], preferences)


def test_partial_results(form, preferences):
    invalid = replace(
        form, vendor_id="vendor-b", knb=None, review_status=ReviewStatus.REVIEW_REQUIRED
    )
    result = evaluate_vendors("run-1", "proc-1", [invalid, form], preferences)
    assert result.status == EvaluationStatus.PARTIAL
    assert result.leaderboard[0].calculation.form.vendor_id == "vendor-a"
    assert result.leaderboard[0].rank == 1
    assert result.excluded_vendors[0].vendor_id == "vendor-b"
    assert {i.code for i in result.excluded_vendors[0].issues} == {
        "REQUIRED_FIELD_MISSING",
        "CONFIRMATION_REQUIRED",
    }


@pytest.mark.parametrize("empty", [True, False])
def test_no_valid_vendors(form, preferences, empty):
    forms = [] if empty else [replace(form, hpb=None)]
    result = evaluate_vendors("run-1", "proc-1", forms, preferences)
    assert result.status == EvaluationStatus.NO_VALID_VENDORS
    assert result.leaderboard == ()
    assert result.issues[0].code == "NO_VALID_VENDORS"
    assert len(result.excluded_vendors) == (0 if empty else 1)


def test_ranking_ties_and_shared_preferences(form, preferences):
    forms = [
        replace(form, vendor_id="expensive", knb=D(20)),
        replace(form, vendor_id="tie-b"),
        replace(form, vendor_id="tie-a"),
    ]
    result = evaluate_vendors("run-1", "proc-1", forms, preferences)
    assert result.status == EvaluationStatus.COMPLETE
    assert [r.calculation.form.vendor_id for r in result.leaderboard] == [
        "tie-b",
        "tie-a",
        "expensive",
    ]
    assert [r.rank for r in result.leaderboard] == [1, 1, 3]
    assert [r.tied for r in result.leaderboard] == [True, True, False]
    assert all(r.calculation.preferences == preferences for r in result.leaderboard)
    assert all(r.calculation.policy == SAMPLE_POLICY for r in result.leaderboard)


def test_display_equality_is_not_a_tie(form, preferences):
    forms = [
        replace(form, vendor_id="higher", knb=D("7.2")),
        replace(form, vendor_id="lower", knb=D("7.1")),
    ]
    result = evaluate_vendors("run-1", "proc-1", forms, preferences)
    assert [r.calculation.form.vendor_id for r in result.leaderboard] == [
        "lower",
        "higher",
    ]
    assert [r.rank for r in result.leaderboard] == [1, 2]
    assert all(not r.tied for r in result.leaderboard)
    assert {r.calculation.hea_display for r in result.leaderboard} == {D(307)}


@pytest.mark.parametrize(
    "amount,display",
    [
        ("0.49", "0"),
        ("0.5", "1"),
        ("2.5", "3"),
    ],
)
def test_display_half_up(form, preferences, amount, display):
    result = calculate_vendor(
        replace(form, hpb=D(0), hpj=D(0), knb=D(amount)), preferences
    )
    assert result.hea == D(amount)
    assert result.hea_display == D(display)


def test_no_intermediate_business_rounding(form, preferences):
    # 1/1.5 + 1/1.5 displays as 1, not 2 from summing rounded components.
    result = calculate_vendor(
        replace(form, hpb=D(1), hpj=D(1), knb=D(0)),
        replace(preferences, preferensi_barang=D(1), preferensi_jasa=D(1)),
    )
    assert result.he_barang == D("0." + "6" * 49 + "7")
    assert result.hea_display == D(1)


def test_context_isolation_including_traps_and_exponent_limits(form, preferences):
    form = replace(form, hpb=D("123.4567"))
    expected = evaluate_vendors("run-1", "proc-1", [form], preferences)
    with localcontext() as ctx:
        ctx.prec = 2
        ctx.rounding = ROUND_DOWN
        ctx.Emax = 2
        ctx.Emin = -2
        ctx.traps[Inexact] = True
        ctx.clear_flags()
        actual = evaluate_vendors("run-1", "proc-1", [form], preferences)
        assert actual == expected
        assert ctx.prec == 2
        assert ctx.rounding == ROUND_DOWN
        assert ctx.traps[Inexact]
        assert not any(ctx.flags.values())


def test_immutable_snapshots_and_new_parameters(form, preferences):
    forms = [form]
    first = evaluate_vendors("run-1", "proc-1", forms, preferences)
    new_prefs = replace(preferences, preferensi_barang=D(0))
    new_policy = replace(SAMPLE_POLICY, policy_id="synthetic-v2", min_tkdn_jasa=D(1))
    forms.clear()
    second = evaluate_vendors("run-2", "proc-1", [form], new_prefs, new_policy)
    assert first.leaderboard[0].calculation.hea == D(307)
    assert second.leaderboard[0].calculation.hea == D(337)
    assert first.preferences == preferences
    assert first.policy == SAMPLE_POLICY
    assert first.evaluation_id != second.evaluation_id
    for obj, field, value in [
        (first, "evaluation_id", "changed"),
        (form, "knb", D(0)),
        (preferences, "preferensi_barang", D(0)),
        (SAMPLE_POLICY, "precision", 28),
        (first.leaderboard[0].calculation, "hea", D(0)),
    ]:
        with pytest.raises(FrozenInstanceError):
            setattr(obj, field, value)


@pytest.mark.parametrize("amount", ["1e1000000", "1e-1000100"])
def test_numeric_capacity_failure_is_explicit(form, preferences, amount):
    with pytest.raises(HEAValidationError) as exc:
        calculate_vendor(replace(form, hpb=D(amount)), preferences)
    assert "NUMERIC_CAPACITY_EXCEEDED" in codes(exc)
