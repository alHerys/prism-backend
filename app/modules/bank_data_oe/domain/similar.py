"""Acuan Mirip (DEC-031, provisional): Referensi Historis found by the meaning
of their uraian when words find fewer than three. A port of the frontend's
domain rule; the scores come from elsewhere, so nothing here calls an AI.

A size number is a number right before `inci`, `inch`, `"`, `mm` (also `mm2`
and `mm²`) or `cm`, or right after `dia.`, `diameter`, `Ø` or `DN`; a decimal
comma counts as a point. Every size number of what is searched must be among
those of an Acuan Mirip ("6 inci" never takes "8 inci"); other numbers (mutu
beton, campuran, tebal, kapasitas) need not match.
"""

import math
import re
from collections.abc import Iterable, Sequence

from .estimate import Reference

# Acuan Mirip are looked for while words find fewer, and added until the
# references (by words and by meaning) reach this many.
ENOUGH = 3

# Digits are 0-9 only, as in the frontend's rule.
_NUMBER = r"([0-9]+(?:[.,/][0-9]+)?)"
_SIZE_AFTER = re.compile(_NUMBER + r'\s*(?:inci|inch|"|mm|cm)')
_SIZE_BEFORE = re.compile(r"(?:dia\.|diameter|ø|dn)\s*" + _NUMBER)


def size_numbers(text: str) -> set[str]:
    """The size numbers of an uraian or of what is searched, ignoring case."""
    lowered = text.lower()
    return {
        number.replace(",", ".")
        for pattern in (_SIZE_AFTER, _SIZE_BEFORE)
        for number in pattern.findall(lowered)
    }


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """The score of two vectors of one model: their cosine, 0 when either is
    all zeros."""
    norms = math.sqrt(math.sumprod(a, a) * math.sumprod(b, b))
    return math.sumprod(a, b) / norms if norms else 0.0


def similar(
    searched: str,
    found: Sequence[Reference],
    candidates: Iterable[tuple[Reference, float]],
    min_score: float,
) -> list[Reference]:
    """The Acuan Mirip of `searched`. `found` are the references its words
    found; `candidates` the other references of the same Satuan Standar, each
    with the score of its uraian. A candidate scoring below `min_score` is
    dropped; the rest are grouped by uraian, ignoring case, and taken from the
    best score, every reference of a group at once, until the references reach
    three. A group whose uraian lacks a size number searched is passed over."""
    total = len(found)
    if total >= ENOUGH:
        return []
    sizes = size_numbers(searched)
    close = [c for c in candidates if c[1] >= min_score]
    groups: dict[str, list[Reference]] = {}
    for reference, _ in sorted(close, key=lambda c: c[1], reverse=True):
        groups.setdefault(reference.description.lower(), []).append(reference)
    taken: list[Reference] = []
    for members in groups.values():
        if total >= ENOUGH:
            break
        if not sizes <= size_numbers(members[0].description):
            continue
        taken += members
        total += len(members)
    return taken
