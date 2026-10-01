"""Exact evidence indexing only; no row pairing, tolerance or score winners."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace

from ..contracts.matching import (
    MatchingCandidates,
    MatchingError,
    MatchStatus,
    MatchSuggestion,
)


@dataclass(frozen=True, slots=True)
class MatchingLimits:
    comparisons: int = 1_000_000
    references: int = 100_000
    components_per_document: int = 20_000
    groups_per_document: int = 32


def normalized(value):
    return " ".join((value or "").casefold().split())


def text(evidence):
    return normalized(evidence.text) if evidence is not None else ""


def context(component):
    return tuple(text(e) for e in component.section_context)


class MatchingBudget:
    def __init__(self, limits):
        self.limits = limits
        self.references = self.comparisons = 0

    def reference(self, count=1):
        self.references += count
        if self.references > self.limits.references:
            raise MatchingError("TECHNICAL_CAPACITY_EXCEEDED")

    def compare(self):
        self.comparisons += 1
        if self.comparisons > self.limits.comparisons:
            raise MatchingError("TECHNICAL_CAPACITY_EXCEEDED")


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


class ConservativeComponentMatcher:
    def __init__(self, limits=None):
        self.limits = limits or MatchingLimits()

    def suggest(self, oe, bid, *, oe_group_id, bid_group_id):
        if (
            len(oe.groups) > self.limits.groups_per_document
            or len(bid.groups) > self.limits.groups_per_document
        ):
            raise MatchingError("TECHNICAL_CAPACITY_EXCEEDED")
        if (
            not oe_group_id
            or not bid_group_id
            or sum(g.group_id == oe_group_id for g in oe.groups) != 1
            or sum(g.group_id == bid_group_id for g in bid.groups) != 1
        ):
            raise MatchingError("INVALID_GROUP_SELECTION")
        if (
            len(oe.components) > self.limits.components_per_document
            or len(bid.components) > self.limits.components_per_document
        ):
            raise MatchingError("TECHNICAL_CAPACITY_EXCEEDED")
        budget = MatchingBudget(self.limits)
        oe_items = [c for c in oe.components if c.group_id == oe_group_id]
        bid_items = [c for c in bid.components if c.group_id == bid_group_id]
        if len({c.candidate_id for c in oe_items}) != len(oe_items) or len(
            {c.candidate_id for c in bid_items}
        ) != len(bid_items):
            raise MatchingError("INVALID_CANDIDATE_IDENTITY")
        by_code, by_description = defaultdict(list), defaultdict(list)
        for component in bid_items:
            if text(component.code):
                budget.reference()
                by_code[component.category, text(component.code)].append(component)
            if text(component.description):
                budget.reference()
                by_description[component.category, text(component.description)].append(
                    component
                )
        suggestions = []
        referenced_bids = Counter()
        for source in oe_items:
            seen = set()
            potential, consistent = [], []
            potential_notices, consistent_notices = set(), set()
            # Incremental index traversal; no Cartesian list/set construction.
            for candidates in (
                by_code.get((source.category, text(source.code)), ()),
                by_description.get((source.category, text(source.description)), ()),
            ):
                for target in candidates:
                    if target.candidate_id in seen:
                        continue
                    budget.compare()
                    budget.reference()
                    seen.add(target.candidate_id)
                    is_consistent, notices = comparison(source, target)
                    budget.reference()
                    potential.append(target.candidate_id)
                    potential_notices.update(notices)
                    if is_consistent:
                        budget.reference()
                        consistent.append(target.candidate_id)
                        consistent_notices.update(notices)
            chosen = consistent or potential
            notices = consistent_notices if consistent else potential_notices
            status = (
                MatchStatus.MATCHED
                if len(consistent) == 1
                else MatchStatus.AMBIGUOUS
                if chosen
                else MatchStatus.UNMATCHED
            )
            budget.reference(1 + len(chosen))
            suggestions.append(
                MatchSuggestion(
                    (source.candidate_id,),
                    tuple(sorted(chosen)),
                    status,
                    tuple(sorted(notices)),
                )
            )
            for candidate_id in chosen:
                budget.reference()
                referenced_bids[candidate_id] += 1
        for index, suggestion in enumerate(suggestions):
            if any(
                referenced_bids[ident] > 1 for ident in suggestion.bid_candidate_ids
            ):
                suggestions[index] = replace(
                    suggestion,
                    status=MatchStatus.AMBIGUOUS,
                    notices=tuple(
                        sorted(
                            set(suggestion.notices) | {"BID_REFERENCED_MULTIPLE_TIMES"}
                        )
                    ),
                )
        for target in bid_items:
            if target.candidate_id not in referenced_bids:
                budget.reference()
                suggestions.append(
                    MatchSuggestion(
                        (), (target.candidate_id,), MatchStatus.UNMATCHED, ("BID_ONLY",)
                    )
                )
        budget.reference(len(oe.groups) - 1 + len(bid.groups) - 1)
        return MatchingCandidates(
            oe.document_id,
            bid.document_id,
            oe_group_id,
            bid_group_id,
            tuple(suggestions),
            tuple(g.group_id for g in oe.groups if g.group_id != oe_group_id),
            tuple(g.group_id for g in bid.groups if g.group_id != bid_group_id),
        )
