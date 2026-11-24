"""Bantuan Estimasi (DEC-027): a price for one Item Pekerjaan from Referensi
Historis. A port of the frontend's domain rule, with the same arithmetic as its
decimal.js estimator: 50 significant digits, half-even, nothing rounded to a
fixed number of places.

A reference matches when its Satuan is exactly the one asked for and its
uraian holds every typed word, ignoring case. The Harga Satuan acuan of
Material and of Jasa is each the middle value of the matching references (an
empty price counts as 0; with an even count the two middle values are
averaged). The Harga Satuan acuan is their sum; totals are Kuantitas times the
Harga Satuan.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal

_CONTEXT = Context(prec=50, rounding=ROUND_HALF_EVEN)
# The page's quantity: a non-negative decimal, such as 10, 2.5 or .5.
_QUANTITY = re.compile(r"(?:\d+(?:\.\d+)?|\.\d+)")


class EstimateError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Reference:
    """What the rule needs of a Referensi Historis. `key` lets the caller find
    the full reference again; an empty price stays None."""

    key: str
    description: str
    unit: str
    material: Decimal | None
    services: Decimal | None


@dataclass(frozen=True)
class Estimate:
    references: tuple[Reference, ...]
    # None when no reference matches.
    material_unit_price: Decimal | None
    services_unit_price: Decimal | None
    unit_price: Decimal | None
    material_total: Decimal | None
    services_total: Decimal | None
    total: Decimal | None


def _words(text: str) -> list[str]:
    return text.lower().split()


def matching(
    references: Iterable[Reference], description: str, unit: str
) -> list[Reference]:
    """References with exactly this Satuan whose uraian holds every word."""
    wanted = _words(description)
    if not wanted:
        return []
    return [
        r
        for r in references
        if r.unit == unit and all(w in r.description.lower() for w in wanted)
    ]


def _middle(values: Sequence[Decimal]) -> Decimal:
    ordered = sorted(values)
    half = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[half]
    return _CONTEXT.divide(_CONTEXT.add(ordered[half - 1], ordered[half]), 2)


def quantity_of(text: str) -> Decimal:
    if not isinstance(text, str) or len(text) > 80 or not _QUANTITY.fullmatch(text):
        raise EstimateError("INVALID_QUANTITY")
    return Decimal(text)


def estimate(
    references: Iterable[Reference], description: str, unit: str, quantity: str
) -> Estimate:
    amount = quantity_of(quantity)
    found = tuple(matching(references, description, unit))
    if not found:
        return Estimate(found, None, None, None, None, None, None)
    material = _middle([r.material or Decimal(0) for r in found])
    services = _middle([r.services or Decimal(0) for r in found])
    material_total = _CONTEXT.multiply(material, amount)
    services_total = _CONTEXT.multiply(services, amount)
    return Estimate(
        references=found,
        material_unit_price=material,
        services_unit_price=services,
        unit_price=_CONTEXT.add(material, services),
        material_total=material_total,
        services_total=services_total,
        # Kuantitas × Harga Satuan acuan, as the page shows the formula.
        total=_CONTEXT.multiply(_CONTEXT.add(material, services), amount),
    )


def unit_total(material: Decimal | None, services: Decimal | None) -> Decimal:
    """Harga Satuan of one reference: Material + Jasa, an empty price as 0."""
    return _CONTEXT.add(material or Decimal(0), services or Decimal(0))


def plain(value: Decimal) -> str:
    """Decimal text as decimal.js `toFixed()` writes it: no exponent, no
    trailing fraction zeros."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text
