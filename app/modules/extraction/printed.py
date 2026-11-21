"""Reads one printed Form A5 figure into a decimal string. Code converts; the
model only copies what is printed.

Form A5 is printed in either convention: `1.026.000.000` and `34,50%`
(Indonesian) or `1,026,000,000` and `52.00%`. The rules, in order:

- `Rp`/`IDR`, spaces and a trailing `,-` are ignored; a lone dash is zero.
- Dots and commas both present: the last one is the decimal mark, the other
  groups thousands.
- One kind, several times: thousands.
- One kind, once: in a percent it is the decimal mark (a percent never needs
  thousands); in money it groups thousands when exactly three digits follow,
  otherwise it is the decimal mark.
- Thousands groups must have three digits. Anything else (a sign, brackets,
  letters, an exponent) is not one clear number and gives None.

A percent must carry `%` and becomes a ratio from 0 to 1 by moving the decimal
point; money must not carry `%`. Nothing is rounded.
"""

import re
from decimal import Decimal

DASHES = frozenset("-–—−")
_CURRENCY = re.compile(r"^(?:rp\.?|idr)", re.IGNORECASE)
_SHAPE = re.compile(r"[0-9]+(?:[.,][0-9]+)*")
_DECIMAL = re.compile(r"[0-9]{1,24}(?:\.[0-9]{1,12})?")


def _grouped(whole: str, mark: str) -> str | None:
    """Digits of `whole` when every group after the first has three digits."""
    groups = whole.split(mark)
    if not 1 <= len(groups[0]) <= 3 or any(len(g) != 3 for g in groups[1:]):
        return None
    return "".join(groups)


def _number(text: str, percent: bool) -> str | None:
    if not _SHAPE.fullmatch(text):
        return None
    dots, commas = text.count("."), text.count(",")
    if dots and commas:
        mark = "." if text.rfind(".") > text.rfind(",") else ","
        group = "," if mark == "." else "."
        if text.count(mark) != 1:
            return None
        whole, fraction = text.split(mark)
        digits = _grouped(whole, group)
        return None if digits is None else f"{digits}.{fraction}"
    if not dots and not commas:
        return text
    mark = "." if dots else ","
    count = dots or commas
    if count > 1:
        return _grouped(text, mark)
    whole, fraction = text.split(mark)
    if not percent and len(fraction) == 3 and len(whole) <= 3:
        return whole + fraction
    return f"{whole}.{fraction}"


def _text(value: Decimal) -> str:
    out = format(value, "f")
    if "." in out:
        out = out.rstrip("0").rstrip(".")
    return out or "0"


def printed_decimal(text: object, *, percent: bool = False) -> str | None:
    """The figure as a nonnegative decimal string (a ratio for a percent), or
    None when the text is not one clear number."""
    if not isinstance(text, str) or len(text) > 80:
        return None
    raw = re.sub(r"\s+", "", text)
    raw = _CURRENCY.sub("", raw)
    if raw.endswith((",-", ".-")):
        raw = raw[:-2]
    is_percent = raw.endswith("%")
    if is_percent:
        raw = raw[:-1]
    if raw in DASHES:
        return "0"
    if is_percent != percent:
        return None
    number = _number(raw, percent)
    if number is None:
        return None
    value = Decimal(number)
    if percent:
        value = value.scaleb(-2)
        if value > 1:
            return None
    out = _text(value)
    return out if _DECIMAL.fullmatch(out) else None
