"""Harga Timpang of one Vendor from the confirmed OE and Rincian Penawaran rows.

Pure functions over the rows the Evaluator confirmed (`spreadsheet_rows`).

Pairing (context-pertamina/domain/price-deviation.md §6–7):

- Only work lines (`ITEM`) are paired; Bab, notes and totals never are.
- A line is known by its printed numbering and its Uraian Pekerjaan, compared
  after collapsing spaces and ignoring letter case. Row positions are never
  used, and numbering alone is not unique (the same number repeats under
  other headings).
- A key found once in the OE and once in the Rincian Penawaran is a pair.
- A key found more than once is told apart by the key of the line's parent
  (the heading it sits under). What is still not one-to-one is not paired.
- A pair whose unit or volume differs is not compared.
- Whatever is not paired or not compared is listed with its reason for the
  Evaluator to check, never counted as Tidak Timpang.

Calculation (§5): each Komponen Item (Material, Jasa) on its own; ratio =
offer unit price / OE unit price, Timpang only when the offer is above 110% of
the OE, on the exact ratio. An OE unit price that is empty or zero, or an
offer unit price that is empty, is not calculated (PD-T08, PD-T09). An offer
of zero against a positive OE price is a confirmed value: ratio 0. A component
with no OE price and no (or a zero) offer price is not a component at all.

Jumlah Harga is volume × unit price, summed per Bab and in total, Material and
Jasa apart, as the browser's calculation did.
"""

import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any, Literal

Category = Literal["MATERIAL", "SERVICE"]
CATEGORIES: tuple[Category, ...] = ("MATERIAL", "SERVICE")
LIMIT = Decimal("1.1")
PRECISION = 50
PAIRING_RULE = "NUMBER_DESCRIPTION_PARENT_V1"
POLICY = (
    "Harga penawaran > 110% OE diklasifikasikan timpang. "
    "Material dan jasa ditinjau terpisah."
)

Reason = Literal[
    "ONLY_IN_OE",
    "ONLY_IN_OFFER",
    "MULTIPLE_CANDIDATES",
    "UNIT_DIFFERS",
    "VOLUME_DIFFERS",
    "OE_PRICE_MISSING",
    "OE_PRICE_ZERO",
    "OFFER_PRICE_MISSING",
]


@dataclass(frozen=True)
class Line:
    """One confirmed row of an OE or Rincian Penawaran table."""

    row_id: str
    source_row: int
    parent_row_id: str | None
    level: int
    number: str
    kind: str
    description: str
    unit: str | None = None
    volume: Decimal | None = None
    material: Decimal | None = None
    services: Decimal | None = None

    def price(self, category: Category) -> Decimal | None:
        return self.material if category == "MATERIAL" else self.services

    @property
    def priced(self) -> bool:
        return self.material is not None or self.services is not None


@dataclass(frozen=True)
class Unevaluated:
    number: str
    description: str
    reason: Reason
    category: Category | None = None
    side: Literal["OE", "OFFER"] = "OE"

    def record(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "description": self.description,
            "category": self.category,
            "side": self.side,
            "reason": self.reason,
        }


@dataclass
class Outcome:
    rows: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    unevaluated: list[Unevaluated] = field(default_factory=list)
    pairs: int = 0

    @property
    def classified(self) -> int:
        return sum(1 for row in self.rows if "classification" in row)

    @property
    def timpang(self) -> int:
        return sum(1 for row in self.rows if row.get("classification") == "TIMPANG")

    @property
    def status(self) -> str:
        return "PARTIAL" if self.unevaluated else "COMPLETE"


def normalized(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip().casefold()


def _key(line: Line) -> tuple[str, str]:
    return (normalized(line.number), normalized(line.description))


def _text(value: Decimal) -> str:
    """Plain decimal text without trailing zeros, as the browser wrote it."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def _ratio_text(value: Decimal) -> str:
    """At least two decimals (1.10, 0.80); longer ones stay exact."""
    text = _text(value)
    decimals = len(text.partition(".")[2])
    return (
        format(Decimal(text).quantize(Decimal("0.01")), "f") if decimals < 2 else text
    )


def pair_lines(
    oe: list[Line], offer: list[Line]
) -> tuple[dict[str, Line], list[Unevaluated]]:
    """OE row id → its offer line, and the lines that could not be paired."""
    oe_by_id = {line.row_id: line for line in oe}
    offer_by_id = {line.row_id: line for line in offer}

    def parent_key(line: Line, rows: dict[str, Line]) -> tuple[str, str] | None:
        parent = rows.get(line.parent_row_id or "")
        return _key(parent) if parent else None

    oe_items = [line for line in oe if line.kind == "ITEM"]
    offer_items = [line for line in offer if line.kind == "ITEM"]
    oe_keys: dict[tuple[str, str], list[Line]] = defaultdict(list)
    offer_keys: dict[tuple[str, str], list[Line]] = defaultdict(list)
    for line in oe_items:
        oe_keys[_key(line)].append(line)
    for line in offer_items:
        offer_keys[_key(line)].append(line)

    pairs: dict[str, Line] = {}
    unpaired: list[Unevaluated] = []
    paired_offer: set[str] = set()
    for key, oe_lines in oe_keys.items():
        offer_lines = offer_keys.get(key, [])
        if len(oe_lines) == 1 and len(offer_lines) == 1:
            pairs[oe_lines[0].row_id] = offer_lines[0]
            paired_offer.add(offer_lines[0].row_id)
            continue
        if not offer_lines:
            unpaired += [
                Unevaluated(line.number, line.description, "ONLY_IN_OE")
                for line in oe_lines
                if line.priced
            ]
            continue
        by_parent_oe: dict[Any, list[Line]] = defaultdict(list)
        by_parent_offer: dict[Any, list[Line]] = defaultdict(list)
        for line in oe_lines:
            by_parent_oe[parent_key(line, oe_by_id)].append(line)
        for line in offer_lines:
            by_parent_offer[parent_key(line, offer_by_id)].append(line)
        for parent, group in by_parent_oe.items():
            candidates = by_parent_offer.get(parent, [])
            if len(group) == 1 and len(candidates) == 1:
                pairs[group[0].row_id] = candidates[0]
                paired_offer.add(candidates[0].row_id)
            else:
                unpaired += [
                    Unevaluated(line.number, line.description, "MULTIPLE_CANDIDATES")
                    for line in group
                    if line.priced
                ]
    for line in offer_items:
        if line.row_id in paired_offer or not line.priced:
            continue
        reason: Reason = (
            "MULTIPLE_CANDIDATES" if _key(line) in oe_keys else "ONLY_IN_OFFER"
        )
        unpaired.append(
            Unevaluated(line.number, line.description, reason, side="OFFER")
        )
    return pairs, unpaired


def _zero() -> dict[str, dict[Category, Decimal]]:
    return {
        "oe": {c: Decimal(0) for c in CATEGORIES},
        "offer": {c: Decimal(0) for c in CATEGORIES},
    }


def _amounts(sums: dict[str, dict[Category, Decimal]]) -> dict[str, Any]:
    return {
        side: {c: _text(sums[side][c]) for c in CATEGORIES} for side in ("oe", "offer")
    }


def calculate(
    oe: list[Line],
    offer: list[Line],
    *,
    oe_name: str,
    offer_name: str,
) -> Outcome:
    """Rows in the OE's printed order: Bab and headings, then one row per
    compared Komponen Item."""
    pairs, unevaluated = pair_lines(oe, offer)
    outcome = Outcome(unevaluated=list(unevaluated), pairs=len(pairs))
    totals = _zero()
    sections: dict[str, dict[str, dict[Category, Decimal]]] = {}
    bab: dict[str, dict[Category, Decimal]] | None = None
    with localcontext() as context:
        context.prec = PRECISION
        context.rounding = ROUND_HALF_EVEN
        for line in oe:
            heading = {
                "description": line.description,
                "group": True,
                "level": line.level,
                **({"number": line.number} if line.number else {}),
            }
            if line.kind == "CATEGORY":
                if line.level == 0:  # a Bab starts its own subtotals
                    bab = _zero() if line.number else None
                    if line.number and bab is not None:
                        sections[line.number] = bab
                outcome.rows.append(heading)
                continue
            if line.kind != "ITEM":
                continue
            match = pairs.get(line.row_id)
            if match is None:
                if not line.priced:
                    outcome.rows.append(heading)
                continue
            if normalized(line.unit) != normalized(match.unit):
                outcome.unevaluated.append(
                    Unevaluated(line.number, line.description, "UNIT_DIFFERS")
                )
                continue
            if line.volume != match.volume:
                outcome.unevaluated.append(
                    Unevaluated(line.number, line.description, "VOLUME_DIFFERS")
                )
                continue
            compared = []
            for category in CATEGORIES:
                oe_price, offer_price = line.price(category), match.price(category)
                if oe_price is None and (offer_price is None or offer_price == 0):
                    continue
                reason: Reason | None = (
                    "OE_PRICE_MISSING"
                    if oe_price is None
                    else "OE_PRICE_ZERO"
                    if oe_price == 0
                    else "OFFER_PRICE_MISSING"
                    if offer_price is None
                    else None
                )
                if reason is not None:
                    outcome.unevaluated.append(
                        Unevaluated(line.number, line.description, reason, category)
                    )
                    continue
                assert oe_price is not None and offer_price is not None
                compared.append((category, oe_price, offer_price))
            if not compared:
                outcome.rows.append(heading)
                continue
            for category, oe_price, offer_price in compared:
                ratio = offer_price / oe_price
                row: dict[str, Any] = {
                    "description": line.description,
                    "category": category,
                    "unit": line.unit or "",
                    "oe": _text(oe_price),
                    "offer": _text(offer_price),
                    "source": f"{oe_name} · baris {line.source_row} / "
                    f"{offer_name} · baris {match.source_row}",
                    "percentageAgainstOE": _ratio_text(ratio),
                    "deviation": _ratio_text(ratio - 1),
                    "classification": "TIMPANG"
                    if offer_price > oe_price * LIMIT
                    else "TIDAK_TIMPANG",
                    "level": line.level,
                    **({"number": line.number} if line.number else {}),
                }
                if line.volume is not None:
                    oe_total = line.volume * oe_price
                    offer_total = line.volume * offer_price
                    for sums in (totals, bab) if bab is not None else (totals,):
                        sums["oe"][category] += oe_total
                        sums["offer"][category] += offer_total
                    row["volume"] = _text(line.volume)
                    row["oeTotal"] = _text(oe_total)
                    row["offerTotal"] = _text(offer_total)
                outcome.rows.append(row)
        outcome.summary = {
            "sections": {number: _amounts(s) for number, s in sections.items()},
            "totals": _amounts(totals),
            "combined": {
                side: _text(totals[side]["MATERIAL"] + totals[side]["SERVICE"])
                for side in ("oe", "offer")
            },
        }
    return outcome
