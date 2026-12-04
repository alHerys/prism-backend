"""Compares one reading with the answer key of its workbook.

Four parts, each counted: the document kind, the detail sheets, the structure
(kind, parent and written number of every row) and the figures (every amount,
volume, unit price and satuan the key names, plus any figure the reading gives
where the key has none). Material and Jasa read for each other are counted apart.

A row the key calls a note (catatan, terbilang, tanda tangan) may be left out
of a reading, and a reading may list a note the key leaves out: neither
carries a figure. Anything else that differs is wrong.

The two files of an OE and Rincian Penawaran pair (`Case.pair`) are also read
together: every priced Item must pair as Harga Timpang pairs it
(`unpaired_items`); one that does not makes both files wrong.

"Perlu dicek" labels are compared once the reader gives them: a row label in
the row's `LABEL_FIELD`, or a sheet warning.
"""

import importlib.util
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from app.modules.price_deviation.domain.stored_calculation import Line, pair_lines

from .book import Case, Expected

# Where a row of the reading carries its failed checks, and the reader's
# module that writes them.
LABEL_FIELD = "checks"
CHECKS_MODULE = "app.modules.extraction.spreadsheet.checks"

_KINDS = {"CATEGORY": "GROUP", "ITEM": "ITEM", "SUBTOTAL": "SUBTOTAL", "TOTAL": "TOTAL"}
NAMES = {
    "material": "jumlah Material",
    "services": "jumlah Jasa",
    "combined": "jumlah gabungan",
    "volume": "volume",
    "unit_price_material": "harga satuan Material",
    "unit_price_services": "harga satuan Jasa",
    "unit": "satuan",
}
_PAIRS = (("material", "services"), ("unit_price_material", "unit_price_services"))


def labels_available() -> bool:
    """Whether the reader checks its tables yet: it adds a row's failed
    checks to `LABEL_FIELD` after the table passes its contract."""
    return importlib.util.find_spec(CHECKS_MODULE) is not None


@dataclass
class Labels:
    # The reading labels a row or warns on a sheet.
    labelled: bool
    # Checks of the key's labels the reading does not show.
    missed: list[str]
    # Labelled rows the key does not expect.
    unexpected: int


@dataclass
class Comparison:
    kind_right: bool
    sheets_right: bool
    rows_right: int = 0
    rows: int = 0
    figures_right: int = 0
    figures: int = 0
    swapped_rows: int = 0
    problems: list[str] = field(default_factory=list)
    labels: Labels | None = None
    # Priced Items that do not pair with the other file of its pair.
    unpaired: int = 0

    @property
    def right(self) -> bool:
        return (
            self.kind_right
            and self.sheets_right
            and self.rows_right == self.rows
            and self.figures_right == self.figures
            and self.unpaired == 0
        )


def kind_of(row: dict[str, Any]) -> str:
    """The reading's row kind in the key's words."""
    if row["kind"] == "NOTE":
        return "NOTE" if row["scope"] == "NONE" else "DETAIL"
    return _KINDS.get(row["kind"], row["kind"])


def _parent(row: dict[str, Any]) -> int | None:
    parent = row.get("parentId")
    return None if parent is None else int(parent.rsplit(":r", 1)[1])


def _value(amount: dict[str, Any] | None) -> Decimal | None:
    if amount is None or amount.get("state") != "VALUE":
        return None
    return Decimal(amount["value"])


def figure_of(row: dict[str, Any], name: str) -> Decimal | None:
    if name.startswith("unit_price_"):
        return _value(
            (row.get("unitPrice") or {}).get(name.removeprefix("unit_price_"))
        )
    return _value(row.get(name))


def _shown(value: Decimal | None) -> str:
    return "kosong" if value is None else format(value.normalize(), "f")


def _derived_ok(expected: Expected, name: str, row: dict[str, Any]) -> bool:
    """A blank unit price, or one worked out as amount ÷ volume and marked
    so (`derived`)."""
    side = name.removeprefix("unit_price_")
    price = (row.get("unitPrice") or {}).get(side)
    got = _value(price)
    if got is None:
        return True
    amount, volume = expected.figures.get(side), expected.figures.get("volume")
    return (
        price.get("derived") is True
        and bool(amount is not None and volume)
        and abs(got * volume - amount) < 1
    )


def _figures(
    out: Comparison, place: str, expected: Expected, got: dict[str, Any] | None
) -> None:
    named = expected.figures
    for name, want in named.items():
        value = figure_of(got, name) if got is not None else None
        if name.startswith("unit_price_") and expected.derived_price and want is None:
            right = got is not None and _derived_ok(expected, name, got)
        else:
            right = got is not None and value == want
        out.figures += 1
        if right:
            out.figures_right += 1
        elif got is not None:
            out.problems.append(
                f"{place} {NAMES[name]} {_shown(value)}, seharusnya {_shown(want)}"
            )
    if expected.kind == "ITEM":
        unit = ((got or {}).get("unit") or {}).get("value")
        out.figures += 1
        if got is not None and unit == expected.unit:
            out.figures_right += 1
        elif got is not None:
            out.problems.append(
                f"{place} satuan {unit!r}, seharusnya {expected.unit!r}"
            )
    if got is None:
        return
    # A figure the key does not name. A TOTAL the key gives as one combined
    # figure is read from the Jasa or Material column too; that is no error.
    skip = {"material", "services"} if "combined" in named else set()
    for name in NAMES:
        if name in named or name in skip or name == "unit":
            continue
        value = figure_of(got, name)
        if value is None:
            continue
        # A unit price worked out from the amount, where the file gives none.
        if name.startswith("unit_price_") and expected.derived_price:
            if _derived_ok(expected, name, got):
                continue
        out.figures += 1
        out.problems.append(f"{place} {NAMES[name]} {_shown(value)}, seharusnya kosong")


def _swapped(expected: Expected, got: dict[str, Any] | None) -> bool:
    if got is None or expected.kind != "ITEM":
        return False
    for first, second in _PAIRS:
        a, b = expected.figures.get(first), expected.figures.get(second)
        if a is None or b is None or a == b:
            continue
        if figure_of(got, first) == b and figure_of(got, second) == a:
            return True
    return False


def _labels(case: Case, sheets: tuple[dict[str, Any], ...]) -> Labels:
    labelled = {
        (sheet["id"], row["sourceRow"])
        for sheet in sheets
        for row in sheet["rows"]
        if row.get(LABEL_FIELD)
    }
    warned = {sheet["id"] for sheet in sheets if sheet.get("warnings")}
    missed, accepted = [], set()
    for label in case.labels:
        rows = {(label.sheet, row) for row in label.rows}
        accepted |= rows | {(label.sheet, row) for row in label.also}
        if not (rows & labelled or (label.sheet_warning and label.sheet in warned)):
            missed.append(label.check)
    return Labels(bool(labelled or warned), missed, len(labelled - accepted))


def compare(
    case: Case,
    document_kind: str,
    sheet_id: str | None,
    sheets: tuple[dict[str, Any], ...],
    *,
    with_labels: bool | None = None,
) -> Comparison:
    """`document_kind`, `sheet_id` and `sheets` as the reader returns them."""
    expected_sheets = [table.sheet for table in case.tables]
    got = {sheet["id"]: sheet for sheet in sheets}
    out = Comparison(
        kind_right=document_kind == case.document_kind,
        sheets_right=set(got) == set(expected_sheets)
        and (sheet_id in got if got else sheet_id is None),
    )
    if not out.kind_right:
        out.problems.append(
            f"jenis dokumen {document_kind}, seharusnya {case.document_kind}"
        )
    if not out.sheets_right:
        out.problems.append(
            f"sheet rincian {sorted(got)}, seharusnya {sorted(expected_sheets)}"
        )
    for table in case.tables:
        sheet = got.get(table.sheet)
        rows = {row["sourceRow"]: row for row in sheet["rows"]} if sheet else {}
        for expected in table.rows:
            place = f"{table.sheet} baris {expected.row}"
            row = rows.pop(expected.row, None)
            kind = kind_of(row) if row is not None else None
            if expected.kind == "NOTE":
                if kind not in (None, "NOTE"):
                    out.rows += 1
                    out.problems.append(f"{place} {kind}, seharusnya NOTE")
                continue
            out.rows += 1
            parent = _parent(row) if row is not None else None
            number = row.get("number", "") if row is not None else None
            numbered = expected.number is None or number == expected.number
            if kind == expected.kind and parent == expected.parent and numbered:
                out.rows_right += 1
            elif kind == expected.kind and parent == expected.parent:
                out.problems.append(
                    f"{place} bernomor {number!r}, seharusnya {expected.number!r}"
                )
            elif row is None:
                out.problems.append(
                    f"{place} tidak terbaca, seharusnya {expected.kind}"
                )
            else:
                out.problems.append(
                    f"{place} {kind} di bawah {parent}, seharusnya {expected.kind} "
                    f"di bawah {expected.parent}"
                )
            _figures(out, place, expected, row)
            if _swapped(expected, row):
                out.swapped_rows += 1
        for number, row in sorted(rows.items()):
            kind = kind_of(row)
            if kind != "NOTE":
                out.rows += 1
                out.problems.append(
                    f"{table.sheet} baris {number} {kind}, seharusnya bukan baris tabel"
                )
    if with_labels is None:
        with_labels = labels_available()
    if with_labels:
        out.labels = _labels(case, sheets)
    return out


def _lines(sheet_id: str | None, sheets: tuple[dict[str, Any], ...]) -> list[Line]:
    """The rows of the table a reading uses first, as Harga Timpang takes the
    confirmed rows."""
    rows = next((sheet["rows"] for sheet in sheets if sheet["id"] == sheet_id), [])
    prices = [row.get("unitPrice") or {} for row in rows]
    return [
        Line(
            row_id=row["id"],
            source_row=row["sourceRow"],
            parent_row_id=row.get("parentId"),
            level=row["level"],
            number=row["number"],
            kind=row["kind"],
            description=row["description"],
            unit=(row.get("unit") or {}).get("value"),
            volume=_value(row.get("volume")),
            material=_value(price.get("material")),
            services=_value(price.get("services")),
        )
        for row, price in zip(rows, prices, strict=True)
    ]


def unpaired_items(oe, vendor) -> list[str]:
    """The priced Items of an OE reading and a Rincian Penawaran reading (each
    with `sheet_id` and `sheets`) that Harga Timpang cannot pair, as
    "<number> <description>"."""
    _, unpaired = pair_lines(
        _lines(oe.sheet_id, oe.sheets), _lines(vendor.sheet_id, vendor.sheets)
    )
    return [f"{line.number} {line.description}".strip() for line in unpaired]
