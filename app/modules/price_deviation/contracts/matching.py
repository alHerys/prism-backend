"""Structural suggestions are unconfirmed, independent of financial results."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from . import WorkbookCandidates


class MatchStatus(StrEnum):
    MATCHED = "MATCHED"
    AMBIGUOUS = "AMBIGUOUS"
    UNMATCHED = "UNMATCHED"


@dataclass(frozen=True, slots=True)
class MatchSuggestion:
    oe_candidate_ids: tuple[str, ...]
    bid_candidate_ids: tuple[str, ...]
    status: MatchStatus
    notices: tuple[str, ...]
    review_status: str = field(default="UNCONFIRMED", init=False)


@dataclass(frozen=True, slots=True)
class MatchingCandidates:
    oe_document_id: str
    bid_document_id: str
    oe_group_id: str
    bid_group_id: str
    suggestions: tuple[MatchSuggestion, ...]
    unselected_oe_group_ids: tuple[str, ...]
    unselected_bid_group_ids: tuple[str, ...]
    review_status: str = field(default="UNCONFIRMED", init=False)


class ComponentMatcher(Protocol):
    def suggest(
        self,
        oe: WorkbookCandidates,
        bid: WorkbookCandidates,
        *,
        oe_group_id: str,
        bid_group_id: str,
    ) -> MatchingCandidates: ...


class MatchingError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def normalized(value):
    return " ".join((value or "").casefold().split())


def text(evidence):
    return normalized(evidence.text) if evidence is not None else ""


def context(component):
    return tuple(text(e) for e in component.section_context)


def comparison(oe, bid):
    notices = []
    if text(oe.code) and text(bid.code) and text(oe.code) != text(bid.code):
        notices.append("CODE_MISMATCH")
    if text(oe.description) != text(bid.description):
        notices.append("DESCRIPTION_MISMATCH")
    if text(oe.unit) != text(bid.unit):
        notices.append("UNIT_MISMATCH")
    if not text(oe.unit) or not text(bid.unit):
        notices.append("UNIT_MISSING")
    if context(oe) != context(bid):
        notices.append("SECTION_MISMATCH")
    oq = oe.quantity.numeric_value if oe.quantity else None
    bq = bid.quantity.numeric_value if bid.quantity else None
    if oq is not None and bq is not None and oq != bq:
        notices.append("QUANTITY_MISMATCH")
    elif oq is None or bq is None:
        notices.append("QUANTITY_UNRESOLVED")
    consistent = not any(
        n in notices
        for n in (
            "CODE_MISMATCH",
            "DESCRIPTION_MISMATCH",
            "UNIT_MISMATCH",
            "UNIT_MISSING",
            "SECTION_MISMATCH",
        )
    )
    return consistent, tuple(notices)
