"""Synthetic domain boundaries independent of document parsing and HEA."""

from dataclasses import FrozenInstanceError, replace
from decimal import MAX_EMAX, Decimal, Inexact, localcontext

import pytest

from app.modules.price_deviation.domain.calculation import evaluate_components
from app.modules.price_deviation.domain.models import (
    Category,
    Classification,
    EvaluationStatus,
    MatchedComponent,
    PriceDeviationValidationError,
    ReviewStatus,
    SourceReference,
)


def component(**changes):
    base = MatchedComponent(
        "pair",
        "proc",
        "vendor",
        "item",
        Category.MATERIAL,
        "oe-item",
        "bid-item",
        SourceReference("oe", "Sheet!A1"),
        SourceReference("bid", "Sheet!B1"),
        Decimal("100"),
        Decimal("110"),
        ReviewStatus.CONFIRMED,
    )
    return replace(base, **changes)


def evaluate(*components):
    return evaluate_components("eval", "proc", "vendor", components)


@pytest.mark.parametrize(
    "bid,expected", [("109.99", False), ("110", False), ("110.01", True), ("0", False)]
)
def test_exact_boundary(bid, expected):
    result = evaluate(component(bid_unit_price=Decimal(bid)))
    assert (result.calculated[0].classification is Classification.TIMPANG) is expected
    assert result.calculated[0].percentage_against_oe == Decimal(bid)


def test_long_coefficient_exact_even_when_reporting_rounds():
    bid = Decimal("1.1" + "0" * 80 + "1")
    result = evaluate(component(oe_unit_price=Decimal(1), bid_unit_price=bid))
    assert result.calculated[0].classification is Classification.TIMPANG
    assert result.calculated[0].ratio == Decimal("1.1")
    assert result.components[0].bid_unit_price == bid


def test_caller_context_does_not_affect_results():
    item = component(
        oe_unit_price=Decimal("3E+10000"), bid_unit_price=Decimal("4E+10000")
    )
    expected = evaluate(item)
    with localcontext() as ctx:
        ctx.prec = 2
        ctx.Emax = 9
        ctx.Emin = -9
        ctx.traps[Inexact] = True
        assert evaluate(item) == expected


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("oe_unit_price", None, "REQUIRED_FIELD_MISSING"),
        ("bid_unit_price", None, "REQUIRED_FIELD_MISSING"),
        ("oe_unit_price", Decimal(0), "ZERO_OE_PROVISIONAL"),
        ("bid_unit_price", Decimal(-1), "NEGATIVE_PRICE_PROVISIONAL"),
        ("oe_unit_price", Decimal(-1), "NEGATIVE_PRICE_PROVISIONAL"),
        ("bid_unit_price", Decimal("NaN"), "NONFINITE_VALUE"),
        ("bid_unit_price", Decimal("sNaN"), "NONFINITE_VALUE"),
        ("oe_unit_price", Decimal("Infinity"), "NONFINITE_VALUE"),
        ("bid_unit_price", 1.2, "DECIMAL_REQUIRED"),
        ("bid_unit_price", True, "DECIMAL_REQUIRED"),
        ("oe_source", None, "SOURCE_REQUIRED"),
        ("bid_source", SourceReference("", "A1"), "REQUIRED_IDENTITY"),
        ("oe_source", SourceReference("oe", ""), "REQUIRED_IDENTITY"),
        ("category", "MATERIAL", "UNSUPPORTED_CATEGORY"),
        ("review_status", "CONFIRMED", "UNSUPPORTED_REVIEW_STATUS"),
        ("review_status", ReviewStatus.REVIEW_REQUIRED, "CONFIRMATION_REQUIRED"),
    ],
)
def test_structured_exclusions(field, value, code):
    result = evaluate(component(**{field: value}))
    assert result.status is EvaluationStatus.NO_VALID_COMPONENTS
    assert not result.calculated
    assert result.excluded[0].issues[0].code == code
    assert all(summary.not_timpang == 0 for summary in result.summaries)


def test_unconfirmed_values_never_enter_arithmetic():
    result = evaluate(
        component(
            review_status=ReviewStatus.REVIEW_REQUIRED, bid_unit_price=Decimal("sNaN")
        )
    )
    assert result.excluded[0].issues[0].code == "CONFIRMATION_REQUIRED"


def test_capacity_is_excluded_without_value_disclosure():
    result = evaluate(component(bid_unit_price=Decimal((0, (9,), MAX_EMAX))))
    assert result.excluded[0].issues[0].code == "NUMERIC_CAPACITY_EXCEEDED"
    assert "9E" not in repr(result.excluded)


def test_categories_independent_and_partial_summary():
    material = component(bid_unit_price=Decimal("125"))
    service = component(
        pair_id="service", category=Category.SERVICE, bid_unit_price=Decimal("80")
    )
    unresolved = component(
        pair_id="unresolved",
        item_id="other",
        oe_item_id="other-oe",
        bid_item_id="other-bid",
        bid_unit_price=None,
    )
    result = evaluate(material, service, unresolved)
    assert result.status is EvaluationStatus.PARTIAL
    assert [
        (s.valid, s.timpang, s.not_timpang, s.unresolved) for s in result.summaries
    ] == [(1, 1, 0, 1), (1, 0, 1, 0)]
    assert evaluate(material, service).status is EvaluationStatus.COMPLETE


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("pair_id", "", "REQUIRED_IDENTITY"),
        ("item_id", "", "REQUIRED_IDENTITY"),
        ("oe_item_id", "", "REQUIRED_IDENTITY"),
        ("bid_item_id", "", "REQUIRED_IDENTITY"),
        ("procurement_id", "other", "IDENTITY_MISMATCH"),
        ("vendor_id", "other", "IDENTITY_MISMATCH"),
    ],
)
def test_component_group_identity_rejection(field, value, code):
    with pytest.raises(PriceDeviationValidationError) as exc:
        evaluate(component(**{field: value}))
    assert code in [issue.code for issue in exc.value.issues]


@pytest.mark.parametrize("field", ["evaluation_id", "procurement_id", "vendor_id"])
def test_missing_group_id(field):
    args = dict(
        evaluation_id="eval", procurement_id="proc", vendor_id="vendor", components=()
    )
    args[field] = ""
    with pytest.raises(PriceDeviationValidationError):
        evaluate_components(**args)


def test_duplicate_errors_deterministic():
    with pytest.raises(PriceDeviationValidationError) as exc:
        evaluate(component(), component())
    assert [issue.code for issue in exc.value.issues] == [
        "DUPLICATE_PAIR",
        "DUPLICATE_ITEM_CATEGORY",
        "REUSED_OE_COMPONENT",
        "REUSED_BID_COMPONENT",
    ]


@pytest.mark.parametrize(
    "changes,code",
    [
        (
            {"pair_id": "second", "oe_item_id": "other", "bid_item_id": "other"},
            "DUPLICATE_ITEM_CATEGORY",
        ),
        (
            {"pair_id": "second", "item_id": "other", "bid_item_id": "other"},
            "REUSED_OE_COMPONENT",
        ),
        (
            {"pair_id": "second", "item_id": "other", "oe_item_id": "other"},
            "REUSED_BID_COMPONENT",
        ),
    ],
)
def test_reused_component_rejected(changes, code):
    with pytest.raises(PriceDeviationValidationError) as exc:
        evaluate(component(), component(**changes))
    assert code in [issue.code for issue in exc.value.issues]


def test_empty_and_immutable_snapshot():
    assert evaluate().status is EvaluationStatus.NO_VALID_COMPONENTS
    items = [component()]
    result = evaluate_components("eval", "proc", "vendor", items)
    items.clear()
    assert len(result.components) == 1
    with pytest.raises(FrozenInstanceError):
        result.components[0].bid_unit_price = Decimal(0)
    with pytest.raises(FrozenInstanceError):
        result.policy.status = "approved"
    assert isinstance(result.calculated, tuple)


def test_policy_rejects_equal_but_wrong_precision_type():
    from app.modules.price_deviation.domain.models import DEMO_POLICY

    with pytest.raises(PriceDeviationValidationError):
        evaluate_components(
            "eval",
            "proc",
            "vendor",
            (component(),),
            replace(DEMO_POLICY, reporting_precision=50.0),
        )


def test_extremely_small_bid_capacity_exclusion():
    from decimal import MIN_EMIN

    result = evaluate(
        component(
            oe_unit_price=Decimal(1), bid_unit_price=Decimal((0, (1,), MIN_EMIN - 100))
        )
    )
    assert result.excluded[0].issues[0].code == "NUMERIC_CAPACITY_EXCEEDED"
