"""Suggestions from independent workbooks never confirm or calculate."""

from dataclasses import FrozenInstanceError, replace

import pytest
from test_xlsx_candidates import cell, fixture, item, parse, row

from app.modules.price_deviation.contracts.matching import MatchingError, MatchStatus
from app.modules.price_deviation.infrastructure.matching import (
    ConservativeComponentMatcher,
    MatchingLimits,
)


def suggest(oe, bid, *, matcher=None, oe_group_id=None, bid_group_id=None):
    return (matcher or ConservativeComponentMatcher()).suggest(
        oe,
        bid,
        oe_group_id=oe_group_id or oe.groups[0].group_id,
        bid_group_id=bid_group_id or bid.groups[0].group_id,
    )


def workbooks(oe_rows, bid_rows, *, groups=1):
    return parse(fixture(*oe_rows, groups=groups), document_id="oe"), parse(
        fixture(*bid_rows, groups=groups), document_id="bid"
    )


def test_reordering_independent_ids_categories_and_missing_prices_do_not_choose_rows():
    oe, bid = workbooks(
        [
            item(5, code="A1", description="Pump"),
            item(6, code="A2", description="Valve"),
        ],
        [
            item(5, code="A2", description="Valve"),
            item(6, code="A1", description="Pump"),
        ],
    )
    result = suggest(oe, bid)
    assert all(s.status == MatchStatus.MATCHED for s in result.suggestions)
    lookup = {c.candidate_id: c for c in bid.components}
    for source, suggestion in zip(oe.components, result.suggestions, strict=True):
        target = lookup[suggestion.bid_candidate_ids[0]]
        assert target.category == source.category
        assert target.description.text == source.description.text
        assert target.row != source.row
    assert result.review_status == "UNCONFIRMED"
    assert all(s.review_status == "UNCONFIRMED" for s in result.suggestions)
    with pytest.raises(FrozenInstanceError):
        result.oe_group_id = "changed"


def test_selection_required_even_one_group_and_unselected_preserved():
    oe, bid = workbooks([item()], [item()], groups=3)
    matcher = ConservativeComponentMatcher()
    with pytest.raises(TypeError):
        matcher.suggest(oe, bid)
    for o, b in [
        ("", bid.groups[0].group_id),
        (oe.groups[0].group_id, ""),
        ("foreign", bid.groups[0].group_id),
    ]:
        with pytest.raises(MatchingError, match="INVALID_GROUP_SELECTION"):
            matcher.suggest(oe, bid, oe_group_id=o, bid_group_id=b)
    result = suggest(
        oe, bid, oe_group_id=oe.groups[1].group_id, bid_group_id=bid.groups[2].group_id
    )
    assert len(result.suggestions) == 2
    assert result.unselected_oe_group_ids == (
        oe.groups[0].group_id,
        oe.groups[2].group_id,
    )
    assert result.unselected_bid_group_ids == (
        bid.groups[0].group_id,
        bid.groups[1].group_id,
    )
    assert len(oe.groups) == len(bid.groups) == 3


def test_repeated_codes_ambiguous_all_ids_and_no_highest_price_selection():
    oe, bid = workbooks([item()], [item(5, price="1"), item(6, price="9999999")])
    result = suggest(oe, bid)
    assert all(s.status == MatchStatus.AMBIGUOUS for s in result.suggestions)
    assert all(len(s.bid_candidate_ids) == 2 for s in result.suggestions)
    assert {i for s in result.suggestions for i in s.bid_candidate_ids} == {
        c.candidate_id for c in bid.components
    }


def test_section_evidence_disambiguates_repeated_codes_descriptions():
    oe, bid = workbooks(
        [row(4, cell("A4", "I"), cell("B4", "North")), item()],
        [
            row(4, cell("A4", "II"), cell("B4", "South")),
            item(5),
            row(6, cell("A6", "I"), cell("B6", "North")),
            item(7),
        ],
    )
    result = suggest(oe, bid)
    matched = [s for s in result.suggestions if s.oe_candidate_ids]
    assert all(s.status == MatchStatus.MATCHED for s in matched)
    target = {c.candidate_id: c for c in bid.components}
    assert all(target[s.bid_candidate_ids[0]].row == 7 for s in matched)
    assert len([s for s in result.suggestions if not s.oe_candidate_ids]) == 2


@pytest.mark.parametrize(
    "changes,notice,status",
    [
        ({"quantity": "3"}, "QUANTITY_MISMATCH", MatchStatus.MATCHED),
        ({"unit": "m3"}, "UNIT_MISMATCH", MatchStatus.AMBIGUOUS),
        (
            {"description": "Different item"},
            "DESCRIPTION_MISMATCH",
            MatchStatus.AMBIGUOUS,
        ),
        ({"code": "B9"}, "CODE_MISMATCH", MatchStatus.AMBIGUOUS),
    ],
)
def test_unique_suggestions_preserve_mismatch_notices(changes, notice, status):
    oe, bid = workbooks([item()], [item(**changes)])
    result = suggest(oe, bid)
    assert all(s.status == status and notice in s.notices for s in result.suggestions)
    assert all(s.review_status == "UNCONFIRMED" for s in result.suggestions)


def test_both_documents_unmatched_items_visible():
    oe, bid = workbooks(
        [item(code="A1", description="Pump")], [item(code="B9", description="Panel")]
    )
    result = suggest(oe, bid)
    assert len(result.suggestions) == 4
    assert all(s.status == MatchStatus.UNMATCHED for s in result.suggestions)
    assert len([s for s in result.suggestions if s.oe_candidate_ids]) == 2
    assert len([s for s in result.suggestions if s.bid_candidate_ids]) == 2


def test_bid_reused_by_multiple_oe_components_requires_review():
    oe, bid = workbooks([item(5), item(6)], [item(5)])
    result = suggest(oe, bid)
    assert all(s.status == MatchStatus.AMBIGUOUS for s in result.suggestions)
    assert all("BID_REFERENCED_MULTIPLE_TIMES" in s.notices for s in result.suggestions)


@pytest.mark.parametrize(
    "field,value",
    [("comparisons", 1), ("references", 1), ("components_per_document", 1)],
)
def test_matching_capacity_raises_never_substitutes_unmatched(field, value):
    oe, bid = workbooks([item(5), item(6)], [item(5), item(6), item(7)])
    matcher = ConservativeComponentMatcher(replace(MatchingLimits(), **{field: value}))
    with pytest.raises(MatchingError, match="TECHNICAL_CAPACITY_EXCEEDED"):
        suggest(oe, bid, matcher=matcher)


def test_large_ambiguous_index_stream_bound_before_edges_materialized():
    oe, bid = workbooks(
        [item(n) for n in range(5, 25)], [item(n) for n in range(5, 25)]
    )
    matcher = ConservativeComponentMatcher(
        MatchingLimits(comparisons=15, references=10000)
    )
    with pytest.raises(MatchingError, match="TECHNICAL_CAPACITY_EXCEEDED"):
        suggest(oe, bid, matcher=matcher)
    matcher = ConservativeComponentMatcher(
        MatchingLimits(comparisons=10000, references=120)
    )
    with pytest.raises(MatchingError, match="TECHNICAL_CAPACITY_EXCEEDED"):
        suggest(oe, bid, matcher=matcher)


def test_missing_code_can_use_description_but_no_unit_synonyms_or_conversion():
    oe, bid = workbooks([item(code="")], [item(code="", unit="each")])
    result = suggest(oe, bid)
    assert all(
        s.status == MatchStatus.AMBIGUOUS and "UNIT_MISMATCH" in s.notices
        for s in result.suggestions
    )


def test_invalid_duplicate_candidate_identity_rejected():
    oe, bid = workbooks([item()], [item()])
    bid = replace(bid, components=bid.components + (bid.components[0],))
    with pytest.raises(MatchingError, match="INVALID_CANDIDATE_IDENTITY"):
        suggest(oe, bid)


def test_matching_group_input_cap_before_materialization():
    oe, bid = workbooks([item()], [item()], groups=2)
    matcher = ConservativeComponentMatcher(MatchingLimits(groups_per_document=1))
    with pytest.raises(MatchingError, match="TECHNICAL_CAPACITY_EXCEEDED"):
        suggest(oe, bid, matcher=matcher)
