"""Bantuan Estimasi (DEC-027, matching as DEC-030): a price for one Item
Pekerjaan from Referensi Historis. A port of the frontend's domain rule, with
the same arithmetic as its decimal.js estimator: 50 significant digits,
half-even, nothing rounded to a fixed number of places.

A reference matches when its Satuan Standar is the one asked for and its
uraian holds every typed word, ignoring case; a number at either end of a
typed word matches whole ("4" is not in "14" or "4,5"). The Harga Satuan acuan of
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

# Satuan Standar (DEC-030): every spelling of the same unit, by its Satuan
# Standar. A spelling outside this list is a Satuan Standar of its own. A new
# spelling is added only when a real OE uses it and Hery approves it, here and
# in the frontend's domain rule.
_SPELLINGS: dict[str, tuple[str, ...]] = {
    "m²": ("m2", "M2", "m²"),
    "m³": ("m3", "M3", "m³"),
    "kg": ("kg", "Kg", "KG"),
    "l": ("ltr", "liter", "l", "L"),
    "ls": ("ls", "Ls", "LS"),
}
_STANDARD = {
    spelling: standard
    for standard, written in _SPELLINGS.items()
    for spelling in written
}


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
    # The Satuan Standar asked for.
    unit: str
    references: tuple[Reference, ...]
    # None when no reference matches.
    material_unit_price: Decimal | None
    services_unit_price: Decimal | None
    unit_price: Decimal | None
    material_total: Decimal | None
    services_total: Decimal | None
    total: Decimal | None


def standard_unit(unit: str) -> str:
    """The Satuan Standar of a Satuan as written, spaces at its ends left out."""
    written = unit.strip()
    return _STANDARD.get(written, written)


def spellings(unit: str) -> tuple[str, ...]:
    """Every spelling of the Satuan Standar of `unit`, `unit` itself for one
    outside the list."""
    standard = standard_unit(unit)
    return _SPELLINGS.get(standard, (standard,))


def _words(text: str) -> list[str]:
    return text.lower().split()


# A number at either end of a typed word matches whole: no digit, nor a `,` or
# `.` joined to a digit, right before or after it. A letter at an end may sit
# inside a longer word. Digits are 0-9 only, as in the frontend's rule.
_NUMBER_START = r"(?<![0-9])(?<![0-9][.,])"
_NUMBER_END = r"(?![0-9])(?![.,][0-9])"


def _word_pattern(word: str) -> re.Pattern[str]:
    return re.compile(
        (_NUMBER_START if word[0] in "0123456789" else "")
        + re.escape(word)
        + (_NUMBER_END if word[-1] in "0123456789" else "")
    )


def matching(
    references: Iterable[Reference], description: str, unit: str
) -> list[Reference]:
    """References with the Satuan Standar of `unit` whose uraian holds every
    word, ignoring case, a number at a word's end matching whole."""
    words = [_word_pattern(w) for w in _words(description)]
    if not words:
        return []
    standard = standard_unit(unit)
    return [
        r
        for r in references
        if standard_unit(r.unit) == standard
        and all(w.search(r.description.lower()) for w in words)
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
    """Bantuan Estimasi from the references whose words match."""
    standard = standard_unit(unit)
    return priced(matching(references, description, standard), standard, quantity)


def priced(found: Sequence[Reference], unit: str, quantity: str) -> Estimate:
    """The Harga Satuan acuan and totals of `found`, references of the Satuan
    Standar `unit`: those words matched, with any Acuan Mirip used."""
    amount = quantity_of(quantity)
    standard = standard_unit(unit)
    found = tuple(found)
    if not found:
        return Estimate(
            unit=standard,
            references=found,
            material_unit_price=None,
            services_unit_price=None,
            unit_price=None,
            material_total=None,
            services_total=None,
            total=None,
        )
    material = _middle([r.material or Decimal(0) for r in found])
    services = _middle([r.services or Decimal(0) for r in found])
    material_total = _CONTEXT.multiply(material, amount)
    services_total = _CONTEXT.multiply(services, amount)
    return Estimate(
        unit=standard,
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
