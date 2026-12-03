"""Checks of a table as read: its arithmetic and its structure, with Decimal.

Before the checks, a subtotal the answer left at the top level is hung under
the top-level Kelompok Pekerjaan whose work it sums
(`hang_subtotals_under_kelompok`): only its figures tell whose it is. One
left there that is neither that Kelompok's nor the whole table's is labelled.

A check never changes a figure the file prints. One that fails becomes an
entry `{code, reason}` in its row's `checks` (the review's "Perlu dicek").

Two figures agree when they are equal once each is rounded to a whole Rupiah
(half up): a difference that rounding takes away is no label.

A Harga Satuan the file does not print, where the row prints its Jumlah and
Volume, is Jumlah ÷ Volume to 15 significant digits (half up, as Excel shows a
figure), marked `derived`, and never labelled.
"""

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any

from app.modules.documents.spreadsheet_contracts import DECIMAL_LENGTH

_RUPIAH = Decimal(1)
SHOWN_DIGITS = 15
# Digits of Decimal arithmetic here: exact for any product or sum of figures of
# the table (at most 80 characters each).
_PRECISION = 1000
# Side of an Item Pekerjaan: its Jumlah, its Harga Satuan, and the label.
_SIDES = (
    ("material", "MATERIAL_AMOUNT", "Volume × harga Material ≠ jumlah"),
    ("services", "SERVICES_AMOUNT", "Volume × harga Jasa ≠ jumlah"),
)
_COMBINED = ("COMBINED_AMOUNT", "Volume × harga ≠ jumlah")
_GROUP_TOTAL = ("GROUP_TOTAL", "Total tidak sama dengan jumlah item")
_PARENT_TOTAL = ("PARENT_TOTAL", "Harga induk ≠ jumlah anaknya")
_TOP_SUBTOTAL = (
    "TOP_SUBTOTAL",
    "Subtotal tidak sama dengan jumlah Kelompok di atasnya",
)
_VOLUME_MISSING = ("VOLUME_MISSING", "Volume tidak terbaca")
_UNIT_MISSING = ("UNIT_MISSING", "Satuan tidak terbaca")
_NUMBER_ORDER = ("NUMBER_ORDER", "Nomor tidak berurutan")
_HIDDEN_ROW = ("HIDDEN_ROW", "Baris tersembunyi")
_REPEATED_COLUMN = "REPEATED_COLUMN"
# A role given to several columns, as a label names it.
ROLE_NAMES = {
    "VOLUME": "Volume",
    "UNIT": "Satuan",
    "UNIT_PRICE_MATERIAL": "Harga Satuan Material",
    "UNIT_PRICE_SERVICES": "Harga Satuan Jasa",
    "UNIT_PRICE_COMBINED": "Harga Satuan",
    "AMOUNT_MATERIAL": "Jumlah Material",
    "AMOUNT_SERVICES": "Jumlah Jasa",
    "AMOUNT_COMBINED": "Jumlah",
}
TOTAL_WARNING = "Total akhir tidak sama dengan jumlah Kelompok Pekerjaan."
SUMMARY_WARNING = "Total tidak sama dengan sheet {}."
LEFT_OUT_WARNING = "Baris berharga di luar uraian: {}."
# Where the Evaluator put the file → what the reading judged it instead.
KIND_WARNINGS = {
    ("OE", "VENDOR_BID"): "Berkas ini tampak seperti Rincian Penawaran, bukan OE.",
    ("VENDOR_BID", "OE"): "Berkas ini tampak seperti OE, bukan Rincian Penawaran.",
}
PRICE_GROUPS_WARNING = (
    "Berkas memuat lebih dari satu Kelompok Harga. Pastikan kelompok yang dipakai."
)
# At most this many rows are named in one warning.
NAMED_ROWS = 10


@dataclass(frozen=True)
class Facts:
    """What the checks need from the workbook that the table does not carry."""

    # Row id → the Harga Satuan of a Harga Gabungan row (an `Amount`). The
    # table has no place for it: Harga Timpang does not compare it.
    combined_prices: Mapping[str, dict[str, Any]]
    # The Jumlah the table has a column for: "material", "services", "combined".
    amount_columns: frozenset[str]
    # Sheet rows that are hidden.
    hidden_rows: frozenset[int]
    # Rows inside the table that print a price but are not in the tree.
    left_out: tuple[int, ...]
    # Sheet row → the roles given to several columns whose columns say
    # different things in that row; the leftmost was read.
    repeated: Mapping[int, tuple[str, ...]]


def _figure(amount: dict[str, Any] | None) -> Decimal | None:
    if amount is None or amount["state"] != "VALUE":
        return None
    return Decimal(amount["value"])


def _agree(one: Decimal, other: Decimal) -> bool:
    with localcontext(prec=_PRECISION):
        return one.quantize(_RUPIAH, ROUND_HALF_UP) == other.quantize(
            _RUPIAH, ROUND_HALF_UP
        )


@dataclass(frozen=True)
class _Sum:
    """A row's figure, or a sum of them: by side while every part is split
    into Material and Jasa, otherwise one figure."""

    sides: tuple[Decimal, Decimal] | None
    total: Decimal

    def __add__(self, other: _Sum) -> _Sum:
        with localcontext(prec=_PRECISION):
            sides = None
            if self.sides is not None and other.sides is not None:
                sides = (
                    self.sides[0] + other.sides[0],
                    self.sides[1] + other.sides[1],
                )
            return _Sum(sides, self.total + other.total)

    def agrees(self, other: _Sum) -> bool:
        if self.sides is not None and other.sides is not None:
            return all(map(_agree, self.sides, other.sides, strict=True))
        return _agree(self.total, other.total)


class _Unknown:
    """A figure that could not be read: a sum with it is not known."""


UNKNOWN = _Unknown()
Figure = _Sum | _Unknown | None


def _own(line: dict[str, Any]) -> Figure:
    """What the row itself prints: None when it prints no figure."""
    if line["scope"] == "COMBINED":
        amounts = (line["combined"],)
    elif line["scope"] == "SPLIT":
        amounts = (line["material"], line["services"])
    else:
        return None
    if any(amount["state"] == "UNAVAILABLE" for amount in amounts):
        return UNKNOWN
    if all(amount["state"] == "BLANK" for amount in amounts):
        return None
    values = [_figure(amount) or Decimal(0) for amount in amounts]
    if line["scope"] == "COMBINED":
        return _Sum(None, values[0])
    with localcontext(prec=_PRECISION):
        return _Sum((values[0], values[1]), values[0] + values[1])


def has_own_volume(line: dict[str, Any]) -> bool:
    """An Item Pekerjaan that reads a Volume other than zero: with priced rows
    under it, those are its parts (handling, installation), Item Pekerjaan
    too, summed with it; it is never a subtotal of them."""
    if line["kind"] != "ITEM":
        return False
    volume = _figure(line.get("volume"))
    return volume is not None and not volume.is_zero()


def _own_as_parent(line: dict[str, Any]) -> Figure:
    """What a row with work under it prints for itself: a figure of zero on
    every side, often shown as "-", is no figure of its own."""
    own = _own(line)
    # No figure is negative, so a total of zero is zero on every side.
    return None if isinstance(own, _Sum) and own.total.is_zero() else own


def _total(figures) -> Figure:
    known = None
    for figure in figures:
        if figure is UNKNOWN:
            return UNKNOWN
        if isinstance(figure, _Sum):
            known = figure if known is None else known + figure
    return known


class _Tree:
    """The rows as the tree of uraian: work under each row, and the subtotal
    and total rows that sum it."""

    def __init__(self, rows: list[dict[str, Any]]):
        self.work: dict[str | None, list[dict[str, Any]]] = {}
        self.totals: dict[str | None, list[dict[str, Any]]] = {}
        for line in rows:
            parent = line.get("parentId")
            if line["kind"] in ("SUBTOTAL", "TOTAL"):
                # A total with no parent is a total of the whole table.
                self.totals.setdefault(parent, []).append(line)
            elif line["kind"] in ("ITEM", "CATEGORY"):
                self.work.setdefault(parent, []).append(line)
        self._values: dict[str, Figure] = {}

    def under(self, line: dict[str, Any]) -> Figure:
        """The sum of the work directly under a row."""
        return _total(self.value(child) for child in self.work.get(line["id"], ()))

    def value(self, line: dict[str, Any]) -> Figure:
        """What a row stands for in its parent's sum: its printed subtotal,
        else its own figure (with the sum of its work when it has its own
        Volume), else the sum of its work."""
        if line["id"] not in self._values:
            printed = [_own(total) for total in self.totals.get(line["id"], ())]
            found = next((figure for figure in printed if figure is not None), None)
            if found is None and has_own_volume(line):
                found = _total((_own(line), self.under(line)))
            elif found is None:
                found = (
                    _own_as_parent(line) if self.work.get(line["id"]) else _own(line)
                )
            if found is None:
                found = self.under(line)
            self._values[line["id"]] = found
        return self._values[line["id"]]


def hang_subtotals_under_kelompok(rows: list[dict[str, Any]]) -> None:
    """Hangs each subtotal at the top level under the top-level Kelompok
    Pekerjaan open above it when it equals the sum of that Kelompok's work,
    as some answers write a Kelompok's subtotal. Any other, such as a sum of
    the whole table, stays at the top level."""
    tree = _Tree(rows)
    group = None
    for line in rows:
        if line["level"] == 0 and line["kind"] in ("CATEGORY", "ITEM"):
            # A top-level Item Pekerjaan closes the Kelompok before it.
            group = line if line["kind"] == "CATEGORY" else None
        elif (
            group is not None
            and line["kind"] == "SUBTOTAL"
            and line["level"] == 0
            and isinstance(own := _own(line), _Sum)
            and isinstance(work := tree.under(group), _Sum)
            and work.agrees(own)
        ):
            line["parentId"] = group["id"]
            line["level"] = 1


def subtotals_after_kelompok(
    rows: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Each subtotal at the top level that is the first total row after the
    work of a top-level Kelompok Pekerjaan, with that Kelompok. A total row
    under the Kelompok, or any at the top level, ends its work: the rows
    after it (PPN, a grand total) are the table's. One that prints no figure
    ends nothing."""
    found = {}
    group = None
    for line in rows:
        if line["level"] == 0 and line["kind"] in ("CATEGORY", "ITEM"):
            group = line if line["kind"] == "CATEGORY" else None
        elif (
            group is not None
            and line["kind"] in ("SUBTOTAL", "TOTAL")
            and line.get("parentId") in (None, group["id"])
            and _own(line) is not None
        ):
            if line["kind"] == "SUBTOTAL" and line.get("parentId") is None:
                found[line["id"]] = group
            group = None
    return found


def _top_subtotal_checks(
    line: dict[str, Any], group: dict[str, Any], tree: _Tree, whole: Figure
) -> list[dict[str, str]]:
    """A subtotal left at the top level after a Kelompok's work equals that
    work, or the sum of the whole table."""
    own, work = _own(line), tree.under(group)
    if not (
        isinstance(own, _Sum) and isinstance(work, _Sum) and isinstance(whole, _Sum)
    ):
        return []
    if work.agrees(own) or whole.agrees(own):
        return []
    return [_check(*_TOP_SUBTOTAL)]


def _sums_to(expected: Figure, totals: list[dict[str, Any]]) -> bool:
    """At least one of the total rows that could be read equals `expected`. A
    row that could not be read is left out; with no sum or no total row to
    compare, there is nothing to say."""
    known = [figure for total in totals if isinstance(figure := _own(total), _Sum)]
    if not isinstance(expected, _Sum) or not known:
        return True
    return any(expected.agrees(figure) for figure in known)


def _sum_checks(line: dict[str, Any], tree: _Tree) -> list[dict[str, str]]:
    """A row with priced work under it: at least one of its subtotal rows,
    and its own figure when it prints one without a Volume of its own (it is
    then a subtotal too), equal the sum of that work."""
    expected = tree.under(line)
    if not isinstance(expected, _Sum):
        return []
    found = []
    if not _sums_to(expected, tree.totals.get(line["id"], [])):
        found.append(_check(*_GROUP_TOTAL))
    own = None if has_own_volume(line) else _own_as_parent(line)
    if isinstance(own, _Sum) and not expected.agrees(own):
        found.append(_check(*_PARENT_TOTAL))
    return found


@dataclass(frozen=True)
class Summary:
    """A summary sheet, such as REKAP: the figures it prints."""

    name: str
    figures: tuple[Decimal, ...]
    # No formula on it is without a stored result.
    complete: bool


@dataclass(frozen=True)
class Totals:
    """What one checked table adds up to, for the summary sheets."""

    # The sum of its Kelompok Pekerjaan.
    whole: Figure
    # The figures of its total rows (JUMLAH, PPN, grand total) that were read.
    printed: tuple[_Sum, ...]


def sheet_warnings(
    document_kind: str, expected_role: str | None, price_groups: int
) -> list[str]:
    """Warnings of every table of the file: a kind unlike where the Evaluator
    put it, which does not refuse it, and more than one Kelompok Harga, which
    the Evaluator confirms (DEC-013)."""
    found = []
    if (kind := KIND_WARNINGS.get((expected_role, document_kind))) is not None:
        found.append(kind)
    if price_groups > 1:
        found.append(PRICE_GROUPS_WARNING)
    return found


def table_check(warning: str) -> str | None:
    """The check of a whole table that a sheet warning reports: `TOTAL` (its
    total rows), `SUMMARY` (the summary sheets); None for any other warning."""
    if warning == TOTAL_WARNING:
        return "TOTAL"
    if warning.startswith(SUMMARY_WARNING.split("{")[0]):
        return "SUMMARY"
    return None


def check_summaries(
    tables: Sequence[tuple[dict[str, Any], Totals]], summaries: Sequence[Summary]
) -> None:
    """Each table's total, or the total of all of them together, is in the
    summary sheets, as one figure or as its Material and its Jasa apart;
    otherwise the table is warned."""
    if not summaries or not all(summary.complete for summary in summaries):
        return
    printed = [figure for summary in summaries for figure in summary.figures]

    def shown(value: Decimal) -> bool:
        return any(_agree(value, other) for other in printed)

    def in_summary(figure: Figure) -> bool:
        if not isinstance(figure, _Sum):
            return False
        if shown(figure.total):
            return True
        # A side of zero may be left blank or written as a dash.
        return figure.sides is not None and all(
            side.is_zero() or shown(side) for side in figure.sides
        )

    together = _total(totals.whole for _, totals in tables)
    if together is UNKNOWN or in_summary(together):
        return
    warning = SUMMARY_WARNING.format(", ".join(summary.name for summary in summaries))
    for table, totals in tables:
        own = [totals.whole, *totals.printed]
        if any(isinstance(figure, _Sum) for figure in own) and not any(
            map(in_summary, own)
        ):
            table["warnings"].append(warning)


def _significant(value: Decimal) -> str:
    """At most 15 significant digits (half up), written without an exponent."""
    if value.is_zero():
        return "0"
    step = Decimal(1).scaleb(value.adjusted() - SHOWN_DIGITS + 1)
    with localcontext(prec=_PRECISION):
        if value.as_tuple().exponent < step.as_tuple().exponent:  # pyright: ignore[reportOperatorIssue]
            value = value.quantize(step, ROUND_HALF_UP)
        return format(value.normalize(), "f")


def _derive(line: dict[str, Any]) -> None:
    """Fills a Harga Satuan the file leaves blank with Jumlah ÷ Volume."""
    volume = _figure(line.get("volume"))
    if line["scope"] != "SPLIT" or volume is None or volume.is_zero():
        return
    prices = line.get("unitPrice") or {}
    filled = dict(prices)
    for side, _, _ in _SIDES:
        amount = _figure(line[side])
        price = prices.get(side)
        if amount is None or (price is not None and price["state"] != "BLANK"):
            continue
        with localcontext(prec=_PRECISION):
            quotient = _significant(amount / volume)
        if len(quotient) > DECIMAL_LENGTH:
            continue
        filled[side] = {
            "state": "VALUE",
            "value": quotient,
            "cell": line[side]["cell"],
            "derived": True,
        }
    if filled != prices:
        for side, _, _ in _SIDES:
            filled.setdefault(
                side, {"state": "BLANK", "value": None, "cell": line[side]["cell"]}
            )
        line["unitPrice"] = {side: filled[side] for side, _, _ in _SIDES}


def _check(code: str, reason: str) -> dict[str, str]:
    return {"code": code, "reason": reason}


def _amount_checks(line: dict[str, Any], facts: Facts) -> list[dict[str, str]]:
    """Volume × Harga Satuan = Jumlah, for each side the row prints."""
    volume = _figure(line.get("volume"))
    prices = line.get("unitPrice") or {}
    if line["scope"] == "COMBINED":
        sides = [("combined", facts.combined_prices.get(line["id"]), *_COMBINED)]
    else:
        sides = [(side, prices.get(side), code, why) for side, code, why in _SIDES]
    found = []
    for side, unit_price, code, reason in sides:
        price = _figure(unit_price)
        amount = _figure(line.get(side))
        if unit_price is not None and unit_price.get("derived"):
            continue
        blank = (line.get(side) or {}).get("state") == "BLANK"
        if amount is None and blank and side in facts.amount_columns:
            amount = Decimal(0)  # a Jumlah column the row leaves blank
        if volume is None or price is None or amount is None:
            continue
        with localcontext(prec=_PRECISION):
            expected = volume * price
        if not _agree(expected, amount):
            found.append(_check(code, reason))
    return found


_DOTTED = re.compile(r"((?:[0-9]+\.)+)([0-9]+)")
_ROMAN = re.compile(r"M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})")
_ROMAN_DIGITS = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}


def _roman(text: str) -> int:
    digits = [_ROMAN_DIGITS[char] for char in text]
    return sum(
        -digit if digit < next_digit else digit
        for digit, next_digit in zip(digits, [*digits[1:], 0], strict=True)
    )


def _places(label: str) -> list[tuple[str, int]]:
    """The numberings a printed number may belong to ("1", "1.2.", "a", "A",
    roman), with its place in each. "I" or "c" may be a letter or roman: the
    letter comes first."""
    text = label.strip().removeprefix("(").rstrip(".)").strip()
    if text.isascii() and text.isdigit():
        return [("1", int(text))]
    if dotted := _DOTTED.fullmatch(text):
        return [(dotted[1], int(dotted[2]))]
    places = []
    if len(text) == 1 and text.isascii() and text.isalpha():
        places.append(("a" if text.islower() else "A", ord(text.lower()) - 96))
    if text and text.isascii() and (text.isupper() or text.islower()):
        if _ROMAN.fullmatch(text.upper()):
            places.append(("i" if text.islower() else "I", _roman(text.upper())))
    return places


def _is_detail(line: dict[str, Any]) -> bool:
    """A Keterangan Pekerjaan: a NOTE that belongs to the work (scope SPLIT or
    COMBINED), unlike a catatan, terbilang or signature (scope NONE)."""
    return line["kind"] == "NOTE" and line["scope"] != "NONE"


def _is_next(option: tuple[str, int], last: dict[str, int]) -> bool:
    """The place follows the last one of its numbering in `last`, or is its
    first place (1) when there is none yet."""
    name, place = option
    return place == last.get(name, 0) + 1


def _out_of_order(rows: list[dict[str, Any]]) -> set[str]:
    """Rows whose number does not follow the one before it in the same
    numbering under the same parent. The first number under a parent is the
    first of its numbering (1, a, A, i, I, or 4.1 under 4), also when a file
    numbers on across Kelompok Pekerjaan; another numbering that starts after
    it may start anywhere."""
    siblings: dict[str | None, list[dict[str, Any]]] = {}
    for line in rows:
        if line["kind"] in ("CATEGORY", "ITEM") or _is_detail(line):
            siblings.setdefault(line.get("parentId"), []).append(line)
    found = set()
    for lines in siblings.values():
        places = [(line, _places(line["number"])) for line in lines]
        counts = Counter(name for _, options in places for name, _ in options)
        last: dict[str, int] = {}
        for line, options in places:
            if not options:
                continue
            # The numbering most of its siblings use. On a tie, one it is next
            # in (a lone I is roman, not the ninth letter), else the letter.
            most = max(counts[name] for name, _ in options)
            tied = [option for option in options if counts[option[0]] == most]
            option = next((o for o in tied if _is_next(o, last)), tied[0])
            name, place = option
            if (not last or name in last) and not _is_next(option, last):
                found.add(line["id"])
            last[name] = place
    return found


def _priced(line: dict[str, Any], facts: Facts) -> bool:
    """The row prints a price other than zero: a Jumlah or a Harga Satuan,
    also the Harga Satuan of a Harga Gabungan row."""
    prices = line.get("unitPrice") or {}
    amounts = (
        line["material"],
        line["services"],
        line.get("combined"),
        prices.get("material"),
        prices.get("services"),
        facts.combined_prices.get(line["id"]),
    )
    return any(
        amount is not None
        and not amount.get("derived")
        and (figure := _figure(amount)) is not None
        and not figure.is_zero()
        for amount in amounts
    )


def _completeness_checks(
    line: dict[str, Any], tree: _Tree, facts: Facts
) -> list[dict[str, str]]:
    """A priced Item Pekerjaan has its Volume and Satuan. One with priced work
    under it, read or not, and no Volume of its own stands for that work, as a
    subtotal does."""
    stands_for_work = tree.under(line) is not None and not has_own_volume(line)
    if not _priced(line, facts) or stands_for_work:
        return []
    found = []
    if (line.get("volume") or {}).get("state") != "VALUE":
        found.append(_check(*_VOLUME_MISSING))
    if (line.get("unit") or {}).get("state") != "VALUE":
        found.append(_check(*_UNIT_MISSING))
    return found


def check_table(table: dict[str, Any], facts: Facts) -> Totals:
    """Adds the derived Harga Satuan and the failed checks to the rows of
    `table` (a `Sheet`), and its warnings."""
    for line in table["rows"]:
        if line["kind"] == "ITEM":
            _derive(line)
    tree = _Tree(table["rows"])
    unordered = _out_of_order(table["rows"])
    # The sum of its Kelompok Pekerjaan.
    whole = _total(tree.value(line) for line in tree.work.get(None, ()))
    loose = subtotals_after_kelompok(table["rows"])
    for line in table["rows"]:
        found = []
        if line["kind"] == "ITEM":
            found += _amount_checks(line, facts) + _completeness_checks(
                line, tree, facts
            )
        if line["kind"] in ("ITEM", "CATEGORY"):
            found += _sum_checks(line, tree)
        if (group := loose.get(line["id"])) is not None:
            found += _top_subtotal_checks(line, group, tree, whole)
        if line["id"] in unordered:
            found.append(_check(*_NUMBER_ORDER))
        # Still read and summed: a hidden price is only pointed out.
        if line["sourceRow"] in facts.hidden_rows and _priced(line, facts):
            found.append(_check(*_HIDDEN_ROW))
        for role in facts.repeated.get(line["sourceRow"], ()):
            reason = f"Dua kolom {ROLE_NAMES[role]} berbeda"
            found.append(_check(_REPEATED_COLUMN, reason))
        if found:
            line["checks"] = found
    # The total rows of the table, such as JUMLAH, PPN and the grand total:
    # one of them is the sum of its Kelompok Pekerjaan.
    finals = tree.totals.get(None, [])
    if not _sums_to(whole, finals):
        table["warnings"].append(TOTAL_WARNING)
    if facts.left_out:
        named = ", ".join(map(str, facts.left_out[:NAMED_ROWS]))
        more = ", …" if len(facts.left_out) > NAMED_ROWS else ""
        table["warnings"].append(LEFT_OUT_WARNING.format(named + more))
    printed = tuple(f for line in finals if isinstance(f := _own(line), _Sum))
    return Totals(whole, printed)
