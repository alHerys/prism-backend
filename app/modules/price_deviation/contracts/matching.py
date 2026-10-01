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
