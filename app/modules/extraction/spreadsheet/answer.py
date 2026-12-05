"""Checks the structure the AI answered and builds the tables from it.

The answer is untrusted. It is used only when every sheet it names exists,
every row and cell it points to holds something in that sheet, a cell given
for a figure holds a number or the text of one, and no row is named twice.
Anything else is a broken answer, treated as no answer.

A table's rows come as lines, one per row (`read_lines`): its number, kind and
level. The tree follows from the levels in sheet order (`_tree`), so it cannot
loop. A subtotal left at the top level hangs under the top-level Kelompok open
above it when its figures sum that Kelompok's work
(`hang_subtotals_under_kelompok`).

Figures come from the cells, never from the answer: numbers as Excel shows
them, text through `printed_decimal` (Indonesian or English, with or without
Rp/IDR). Text that is not one clear number, a dash, a negative number or a
formula without a stored result is UNAVAILABLE. The table is the contract the
review already uses (`Sheet`); levels follow the tree. Each table is then
checked (`checks`), with what of the workbook the table does not carry.
"""

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from app.modules.documents.spreadsheet_contracts import MAX_ROWS, Sheet
from app.modules.extraction.printed import DASHES, printed_decimal
from app.modules.price_deviation.contracts import ValueStatus
from app.modules.price_deviation.infrastructure.xlsx_parser import (
    WorkbookCell,
    WorkbookSheet,
    column_name,
)

from .checks import (
    Facts,
    Summary,
    Totals,
    check_summaries,
    check_table,
    hang_subtotals_under_kelompok,
    sheet_warnings,
)
from .request import CELL_ROLES, COLUMN_ROLES, DOCUMENT_KINDS, LINE_KINDS, plain_decimal

KINDS = {
    "GROUP": "CATEGORY",
    "ITEM": "ITEM",
    "DETAIL": "NOTE",
    "SUBTOTAL": "SUBTOTAL",
    "TOTAL": "TOTAL",
    "NOTE": "NOTE",
}
SPLIT_ROLES = (
    "UNIT_PRICE_MATERIAL",
    "UNIT_PRICE_SERVICES",
    "AMOUNT_MATERIAL",
    "AMOUNT_SERVICES",
)
# Where a figure the table has no column for is shown as blank.
FALLBACK_ROLES = (
    "AMOUNT_COMBINED",
    "AMOUNT_MATERIAL",
    "AMOUNT_SERVICES",
    "UNIT_PRICE_COMBINED",
    "UNIT_PRICE_MATERIAL",
    "UNIT_PRICE_SERVICES",
    "DESCRIPTION",
)
MAX_LEVEL = 64
# The kop a table carries (`Sheet.heading`): cells, and characters per cell.
HEADING_CELLS = 200
HEADING_TEXT = 1000
_COLUMN = re.compile(r"[A-Z]{1,3}")
# `<row> <kind><level>`, then ` <ROLE>=<cell>` for a figure outside its column.
_LINE = re.compile(r"([0-9]{1,7}) ([A-Z])([0-9]{1,3})((?: [A-Z_]+=[^ =]+)*)")
_LETTERS = {kind: letter for letter, kind in LINE_KINDS.items()}
# A deeper row's number written in a description column, as the browser's
# reader knew it: roman (I-X), one capital letter, or a dotted number. Words
# such as "CV" or "mm" and plain counts stay description.
_NUMBER_IN_DESCRIPTION = re.compile(r"[IVX]+|[A-Z]|[0-9]+(?:\.[0-9]+)+")
# Rows that other rows can hang under.
PARENT_KINDS = ("GROUP", "ITEM")
# Roles of several columns by design: the numbering and the description move
# right with depth.
SPREAD_ROLES = ("NUMBER", "DESCRIPTION")
# Column roles never pointed to per row: the number and the unit are read from
# their columns. An answer that points one anyway is read as if it did not.
READ_FROM_COLUMN = ("NUMBER", "UNIT", "IGNORE")
# Roles read for Item Pekerjaan and Keterangan only.
ITEM_ROLES = (
    "VOLUME",
    "UNIT",
    "UNIT_PRICE_MATERIAL",
    "UNIT_PRICE_SERVICES",
    "UNIT_PRICE_COMBINED",
)
_UNREADABLE_TEXT = (
    ValueStatus.MISSING_CACHE,
    ValueStatus.ERROR,
    ValueStatus.BOOLEAN,
    ValueStatus.INVALID,
    ValueStatus.NONFINITE,
)


class BrokenAnswer(ValueError):
    """The answer cannot be used. `reason` names the check; it never carries
    content, so it is safe to log."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        # A name from the answer's own vocabulary, such as `role=TOTAL`.
        self.detail = detail

    @property
    def failure(self) -> str:
        """The reading's failure, as logged."""
        detail = f" {self.detail}" if self.detail else ""
        return f"INVALID_ANSWER reason={self.reason}{detail}"


@dataclass(frozen=True)
class Line:
    """One row of a table as the AI answered it."""

    row: int
    kind: str
    level: int
    # (role, cell address) of each figure outside its role's column.
    cells: tuple[tuple[str, str], ...]

    @property
    def text(self) -> str:
        """The line as the AI writes it."""
        cells = "".join(f" {role}={cell}" for role, cell in self.cells)
        return f"{self.row} {_LETTERS[self.kind]}{self.level}{cells}"


def read_lines(text: Any) -> list[Line]:
    """The lines of a table's `rows`, in the order given. Blank lines are
    skipped; spaces around and between the parts do not matter."""
    _require(isinstance(text, str), "ROWS")
    lines = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        match = _LINE.fullmatch(" ".join(raw.split()))
        _require(match, "LINE")
        assert match is not None
        number, letter, level, cells = match.groups()
        _require(letter in LINE_KINDS, "ROW_KIND")
        pairs = tuple(
            (role, cell) for role, cell in (pair.split("=") for pair in cells.split())
        )
        lines.append(Line(int(number), LINE_KINDS[letter], int(level), pairs))
    return lines


@dataclass(frozen=True)
class Answer:
    document_kind: str
    # `Sheet` JSON, one per detail table; the first is the one to use.
    tables: tuple[dict[str, Any], ...]
    # Sheet name → its rows that print a price but are left out of its table.
    left_out: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    # What of the answer was not used, for the log: HEADER_ROW for a heading
    # row that holds nothing, a role for a cell pointed to per row that is
    # read from its column (READ_FROM_COLUMN) → how many times.
    unused: Mapping[str, int] = field(default_factory=dict)


def _require(condition: object, reason: str) -> None:
    if not condition:
        raise BrokenAnswer(reason)


def _fields(value: Any, keys: tuple[str, ...], reason: str) -> dict[str, Any]:
    _require(isinstance(value, dict) and all(key in value for key in keys), reason)
    return value


def _integer(value: Any) -> bool:
    return type(value) is int


def _column_number(letters: str) -> int:
    number = 0
    for char in letters:
        number = number * 26 + ord(char) - 64
    return number


def _text_of(cell: WorkbookCell) -> str | None:
    if cell.status in (ValueStatus.TEXT, ValueStatus.TEXT_CACHE):
        return (cell.text or "").strip() or None
    if cell.status == ValueStatus.NUMERIC and cell.number is not None:
        return plain_decimal(cell.number)
    return None


def _figure_like(cell: WorkbookCell) -> bool:
    """A number, a formula without a stored result, or the text of one clear
    number. A formula that gives words, an error or a boolean is none."""
    if cell.status == ValueStatus.NUMERIC or cell.status in (
        ValueStatus.MISSING_CACHE,
        ValueStatus.EMPTY_CACHE,
    ):
        return True
    text = _text_of(cell)
    return text is not None and text not in DASHES and printed_decimal(text) is not None


def _amount(cell: WorkbookCell | None, address: str) -> dict[str, Any]:
    if cell is None:
        return {"state": "BLANK", "value": None, "cell": address}
    source: dict[str, Any] = {"cell": address}
    if cell.formula is not None and len(cell.formula) <= 8192:
        source["formula"] = cell.formula
    state, value = "UNAVAILABLE", None
    if cell.status == ValueStatus.EMPTY_CACHE:
        # A formula that gives empty text on purpose, such as `IF(…,"",…)`.
        state = "BLANK"
    elif cell.status == ValueStatus.NUMERIC and cell.number is not None:
        text = plain_decimal(cell.number)
        if cell.number >= 0 and len(text) <= 80:
            state, value = "VALUE", text
    elif cell.status in (ValueStatus.TEXT, ValueStatus.TEXT_CACHE):
        raw = (cell.text or "").strip()
        if not raw:
            state = "BLANK"
        elif raw not in DASHES:
            value = printed_decimal(raw)
            state = "VALUE" if value is not None else "UNAVAILABLE"
    return {"state": state, "value": value, **source}


def _text(cell: WorkbookCell | None, address: str) -> dict[str, Any]:
    if cell is not None and cell.status in _UNREADABLE_TEXT:
        return {"state": "UNAVAILABLE", "value": None, "cell": address}
    text = _text_of(cell) if cell is not None else None
    if text is None:
        return {"state": "BLANK", "value": None, "cell": address}
    return {"state": "VALUE", "value": text[:1000], "cell": address}


def _columns(
    raw: Any, filled: set[int]
) -> tuple[dict[str, list[int]], tuple[int, ...]]:
    """Role → its columns, left to right. NUMBER and DESCRIPTION may have
    several (`SPREAD_ROLES`); another role given to several columns is read
    from the leftmost, and a row where another one says otherwise is labelled
    (`_Table.repeated`). A column given a role holds something in the sheet,
    except a DESCRIPTION column inside the sheet (between its first and last
    column that hold something): a heading merged over the description
    columns also covers the deeper ones a shallow table never writes in, so
    the same columns can describe every table of a workbook. Such a column
    adds nothing and is left out.

    Also the columns given no role whose text is description too: a
    specification under an Item goes on to the right of the description
    columns, in columns only its own rows write in, which the AI may leave
    out. They run from the first description column up to the first column
    with a role (IGNORE too) after the last one; past the last column with a
    role there are none."""
    _require(isinstance(raw, list), "COLUMNS")
    roles: dict[str, list[int]] = {}
    ignored: set[int] = set()
    seen: set[int] = set()
    for entry in raw:
        entry = _fields(entry, ("column", "role"), "COLUMNS")
        letters, role = entry["column"], entry["role"]
        _require(isinstance(letters, str) and _COLUMN.fullmatch(letters), "COLUMN")
        column = _column_number(letters)
        _require(column not in seen, "COLUMN_REPEATED")
        seen.add(column)
        _require(role in COLUMN_ROLES, "COLUMN_ROLE")
        if role == "IGNORE":
            ignored.add(column)
            continue
        if column not in filled:
            inside = min(filled) < column < max(filled)
            _require(role == "DESCRIPTION" and inside, "COLUMN_NOT_IN_SHEET")
            continue
        roles.setdefault(role, []).append(column)
    _require("DESCRIPTION" in roles, "NO_DESCRIPTION_COLUMN")
    for columns in roles.values():
        columns.sort()
    described = roles["DESCRIPTION"]
    named = ignored.union(*roles.values())
    stop = min((c for c in named if c > described[-1]), default=described[-1])
    unroled = tuple(c for c in range(described[0] + 1, stop) if c not in named)
    return roles, unroled


def _overrides(
    pairs: Iterable[tuple[str, str]],
    cells: dict[str, WorkbookCell],
    unused: Counter[str],
) -> dict[str, WorkbookCell]:
    found: dict[str, WorkbookCell] = {}
    for role, address in pairs:
        if role in READ_FROM_COLUMN:
            unused[role] += 1
            continue
        if role not in CELL_ROLES:
            raise BrokenAnswer("CELL_ROLE", f"role={role[:40]}")
        _require(role not in found, "CELL_REPEATED")
        _require(address in cells, "CELL_NOT_IN_SHEET")
        cell = cells[address]
        if role == "DESCRIPTION":
            _require(_text_of(cell) is not None, "CELL_NOT_TEXT")
        else:
            _require(_figure_like(cell), "CELL_NOT_A_NUMBER")
        found[role] = cell
    return found


class _Table:
    """One detail table: the sheet's cells and the roles of its columns."""

    def __init__(
        self,
        sheet: WorkbookSheet,
        roles: dict[str, list[int]],
        unroled: tuple[int, ...],
    ):
        self.sheet = sheet
        self.roles = roles
        # Columns without a role whose text, not a number, is description too.
        self.unroled = unroled
        self.cells = {cell.coordinate: cell for cell in sheet.cells}
        self.split = any(role in roles for role in SPLIT_ROLES)
        # Role → its columns after the leftmost, for a role given to several.
        self.doubles = {
            role: columns[1:]
            for role, columns in roles.items()
            if role not in SPREAD_ROLES and len(columns) > 1
        }

    def repeated(
        self, row: int, kind: str, overrides: dict[str, WorkbookCell]
    ) -> list[str]:
        """The roles given to several columns that this row reads, where
        another of the columns holds something other than the leftmost one."""
        found = []
        for role, others in self.doubles.items():
            if role in overrides:
                continue
            # Only Item Pekerjaan and Keterangan are read for these.
            if role in ITEM_ROLES and kind not in ("ITEM", "DETAIL"):
                continue
            read = self._value(role, self.roles[role][0], row)
            for column in others:
                other = self._value(role, column, row)
                if other[0] != "BLANK" and other != read:
                    found.append(role)
                    break
        return found

    def _value(self, role: str, column: int, row: int) -> tuple[str, Any]:
        address = f"{column_name(column)}{row}"
        cell = self.cells.get(address)
        if role == "UNIT":
            shown = _text(cell, address)
            return shown["state"], shown["value"]
        shown = _amount(cell, address)
        value = shown["value"]
        return shown["state"], Decimal(value) if value is not None else None

    def address(self, role: str, row: int) -> str | None:
        columns = self.roles.get(role)
        return f"{column_name(columns[0])}{row}" if columns else None

    def figure(self, role: str, row: int, overrides: dict[str, WorkbookCell]):
        if role in overrides:
            cell = overrides[role]
            return _amount(cell, cell.coordinate)
        address = self.address(role, row)
        if address is None:
            fallback = next(
                self.address(other, row)
                for other in FALLBACK_ROLES
                if other in self.roles
            )
            return {"state": "BLANK", "value": None, "cell": fallback}
        return _amount(self.cells.get(address), address)

    def row(
        self,
        number: int,
        kind: str,
        parent: int | None,
        level: int,
        overrides: dict[str, WorkbookCell],
    ) -> dict[str, Any]:
        name = self.sheet.name
        out: dict[str, Any] = {"id": f"{name}:r{number}", "sourceRow": number}
        if parent is not None:
            out["parentId"] = f"{name}:r{parent}"
        out["level"] = level
        # The first numbering column that holds something in this row.
        label = next(
            (
                cell
                for column in self.roles.get("NUMBER", ())
                if (cell := self.cells.get(f"{column_name(column)}{number}"))
                and _text_of(cell)
            ),
            None,
        )
        position = "NO"
        if "DESCRIPTION" in overrides:
            described = [overrides["DESCRIPTION"]]
        else:
            described = [
                cell
                for column in sorted((*self.roles["DESCRIPTION"], *self.unroled))
                if (cell := self.cells.get(f"{column_name(column)}{number}"))
                and (
                    column not in self.unroled
                    or (_text_of(cell) is not None and not _figure_like(cell))
                )
            ]
        texts = [(cell, _text_of(cell)) for cell in described]
        if label is None:
            # One column describes shallow rows and numbers deeper ones, and the
            # AI gave it to the description: a first description cell that is
            # only a number or "-", with more description after it, is the
            # row's number or bullet.
            shown = [
                (cell, text)
                for cell, text in texts
                if text or cell.status in (ValueStatus.MISSING_CACHE, ValueStatus.ERROR)
            ]
            first = shown[0][1] if shown else None
            if (
                len(shown) > 1
                and first
                and (first == "-" or _NUMBER_IN_DESCRIPTION.fullmatch(first))
            ):
                label, position = shown[0][0], "CHILD"
                texts = [(cell, text) for cell, text in texts if cell is not label]
        label_text = _text_of(label) if label is not None else None
        out["description"] = " ".join(text for _, text in texts if text)[:20_000]
        out["descriptionCells"] = [
            cell.coordinate
            for cell, text in texts
            if text or cell.status in (ValueStatus.MISSING_CACHE, ValueStatus.ERROR)
        ][:64]
        out["number"] = ""
        if label is not None and label_text == "-":
            out["bullet"] = {"value": "-", "cell": label.coordinate}
        elif (
            label is not None
            and label_text
            # A title merged over the numbering column is no number.
            and label_text != out["description"].strip()
        ):
            out["number"] = label_text[:100]
            out["numberSource"] = {"cell": label.coordinate, "position": position}
        out["descriptionUnavailable"] = any(
            cell.status in (ValueStatus.MISSING_CACHE, ValueStatus.ERROR)
            for cell in described
        )
        out["kind"] = KINDS[kind]
        if kind == "NOTE":
            scope = "NONE"
        elif not self.split or "AMOUNT_COMBINED" in overrides:
            scope = "COMBINED"
        else:
            scope = "SPLIT"
        out["scope"] = scope
        out["material"] = self.figure("AMOUNT_MATERIAL", number, overrides)
        out["services"] = self.figure("AMOUNT_SERVICES", number, overrides)
        if scope == "COMBINED":
            out["combined"] = self.figure("AMOUNT_COMBINED", number, overrides)
        if kind in ("ITEM", "DETAIL"):
            unit = self.address("UNIT", number)
            if unit is not None:
                out["unit"] = _text(self.cells.get(unit), unit)
            if "VOLUME" in self.roles or "VOLUME" in overrides:
                out["volume"] = self.figure("VOLUME", number, overrides)
            prices = ("UNIT_PRICE_MATERIAL", "UNIT_PRICE_SERVICES")
            if scope == "SPLIT" and any(
                role in self.roles or role in overrides for role in prices
            ):
                out["unitPrice"] = {
                    "material": self.figure(prices[0], number, overrides),
                    "services": self.figure(prices[1], number, overrides),
                }
        return out


def _table(
    raw: Any,
    sheets: dict[str, WorkbookSheet],
    warnings: list[str],
    unused: Counter[str],
) -> tuple[dict[str, Any], Totals, tuple[int, ...]] | None:
    """The table one entry of the answer reads, or None when it holds notes
    only."""
    table = _fields(raw, ("sheet", "header_rows", "columns", "rows"), "TABLE")
    sheet = sheets.get(table["sheet"]) if isinstance(table["sheet"], str) else None
    _require(sheet is not None, "UNKNOWN_SHEET")
    assert sheet is not None
    filled = {cell.row for cell in sheet.cells}
    headers = table["header_rows"]
    _require(
        isinstance(headers, list) and all(_integer(r) for r in headers), "HEADER_ROW"
    )
    # A heading merged over several rows holds its text in some of them only;
    # the rows of it that hold nothing are left out.
    named = len(headers)
    headers = [r for r in headers if r in filled]
    _require(headers, "HEADER_ROW")
    if len(headers) < named:
        unused["HEADER_ROW"] += named - len(headers)
    view = _Table(sheet, *_columns(table["columns"], {c.column for c in sheet.cells}))
    kept: dict[int, Line] = {}
    for line in read_lines(table["rows"]):
        _require(line.row in filled, "ROW_NOT_IN_SHEET")
        _require(line.row not in kept, "ROW_REPEATED")
        kept[line.row] = line
    _require(kept, "EMPTY_TABLE")
    _require(len(kept) <= MAX_ROWS, "TOO_MANY_ROWS")
    rows = []
    combined_prices = {}
    repeated = {}
    body_end = max((n for n, line in kept.items() if line.kind != "NOTE"), default=0)
    for number, (parent, level) in _tree([kept[n] for n in sorted(kept)]).items():
        _require(level <= MAX_LEVEL, "TOO_DEEP")
        entry = kept[number]
        overrides = _overrides(entry.cells, view.cells, unused)
        line = view.row(number, entry.kind, parent, level, overrides)
        if not _in_table(entry, line, body_end):
            continue
        rows.append(line)
        if roles := view.repeated(number, entry.kind, overrides):
            repeated[number] = tuple(roles)
        if line["scope"] == "COMBINED" and (
            "UNIT_PRICE_COMBINED" in view.roles or "UNIT_PRICE_COMBINED" in overrides
        ):
            combined_prices[line["id"]] = view.figure(
                "UNIT_PRICE_COMBINED", number, overrides
            )
    if not rows:
        return None
    hang_subtotals_under_kelompok(rows)
    out: dict[str, Any] = {"id": sheet.name, "name": sheet.name}
    if heading := _heading(sheet, min(headers)):
        out["heading"] = heading
    out |= {"rows": rows, "warnings": warnings}
    try:
        Sheet.model_validate(out)
    except ValidationError as exc:
        raise BrokenAnswer("TABLE_CONTRACT") from exc
    facts = Facts(
        combined_prices=combined_prices,
        amount_columns=frozenset(
            role.removeprefix("AMOUNT_").lower()
            for role in view.roles
            if role.startswith("AMOUNT_")
        ),
        hidden_rows=sheet.hidden_rows,
        left_out=_left_out(view, min(kept), {line["sourceRow"] for line in rows}),
        repeated=repeated,
    )
    return out, check_table(out, facts), facts.left_out


def _in_table(entry: Line, line: dict[str, Any], body_end: int) -> bool:
    """Whether a row read from the answer is part of the table. A note is only
    inside it, above its last other row, and with text under Uraian: the
    amount in words, place and date and signatures below are not."""
    if entry.kind != "NOTE":
        return True
    return entry.row < body_end and bool(line["description"].strip())


def _heading(sheet: WorkbookSheet, first_header: int) -> list[str]:
    """The kop, as the browser's OE reader keeps it: every text cell above the
    table's first header row, in reading order, within the `Sheet` limits.
    Bank Data OE finds the Fungsi of an OE Historis in it."""
    return [
        (cell.text or "")[:HEADING_TEXT]
        for cell in sheet.cells
        if cell.row < first_header
        and cell.status in (ValueStatus.TEXT, ValueStatus.TEXT_CACHE)
        and (cell.text or "").strip()
    ][:HEADING_CELLS]


def _tree(lines: list[Line]) -> dict[int, tuple[int | None, int]]:
    """Row → its parent and level, for the lines in sheet order.

    A row hangs under the nearest Kelompok or Item Pekerjaan above it that is
    one level up, or under the deepest one open when its level skips ahead; a
    Kelompok or Item Pekerjaan closes the deeper ones. Some answers write a
    Keterangan and a subtotal at the level of the row they belong to instead
    of one below it, as asked (`_written_beside`): in such a table each is
    read one level deeper, a subtotal only beside an open Kelompok."""
    beside = _written_beside(lines)
    open_rows: list[Line] = []
    out = {}
    for line in lines:
        level = line.level
        if beside and line.kind == "DETAIL":
            level += 1
        elif (
            beside
            and line.kind == "SUBTOTAL"
            and level < len(open_rows)
            and open_rows[level].kind == "GROUP"
        ):
            level += 1
        level = min(level, len(open_rows))
        out[line.row] = (open_rows[level - 1].row if level else None, level)
        if line.kind in PARENT_KINDS:
            del open_rows[level:]
            open_rows.append(line)
    return out


def _written_beside(lines: list[Line]) -> bool:
    """Whether the table writes the rows that belong to another at that row's
    level: more of its Keterangan sit at the level of the row they follow than
    one below it, counting each subtotal at the top level while a Kelompok is
    open as one more (a grand total is a T, so such a subtotal is the
    Kelompok's)."""
    open_kinds: list[str] = []
    beside = below = 0
    for line in lines:
        if line.kind in PARENT_KINDS:
            del open_kinds[min(line.level, len(open_kinds)) :]
            open_kinds.append(line.kind)
        elif line.kind == "DETAIL" and open_kinds:
            beside += line.level == len(open_kinds) - 1
            below += line.level == len(open_kinds)
        elif line.kind == "SUBTOTAL" and open_kinds[:1] == ["GROUP"]:
            beside += line.level == 0
    return beside > below


def _left_out(view: _Table, first: int, in_table: set[int]) -> tuple[int, ...]:
    """Rows below the first answered row that print a price other than zero in
    a price column but are not in the table, a note included. Rows above it,
    such as a row of column numbers under the headings, are not looked at; a
    date, such as the one beside a signature, is no price."""
    columns = {
        column
        for role, found in view.roles.items()
        if role.startswith(("UNIT_PRICE_", "AMOUNT_"))
        for column in found
    }
    rows = set()
    for cell in view.sheet.cells:
        if (
            first < cell.row
            and cell.row not in in_table
            and cell.column in columns
            and cell.number_format != "date"
        ):
            amount = _amount(cell, cell.coordinate)
            if amount["state"] == "VALUE" and not Decimal(amount["value"]).is_zero():
                rows.add(cell.row)
    return tuple(sorted(rows))


def _summary(sheet: WorkbookSheet) -> Summary:
    figures = []
    for cell in sheet.cells:
        amount = _amount(cell, cell.coordinate)
        if amount["state"] == "VALUE":
            figures.append(Decimal(amount["value"]))
    complete = not any(cell.status == ValueStatus.MISSING_CACHE for cell in sheet.cells)
    return Summary(sheet.name, tuple(figures), complete)


def read_answer(
    data: Any, sheets: tuple[WorkbookSheet, ...], expected_role: str | None
) -> Answer:
    """`expected_role`: where the Evaluator put the file (OE, VENDOR_BID), or
    None when not known."""
    answer = _fields(
        data, ("document_kind", "price_groups", "summary_sheets", "tables"), "ANSWER"
    )
    kind = answer["document_kind"]
    _require(kind in DOCUMENT_KINDS, "DOCUMENT_KIND")
    groups = answer["price_groups"]
    _require(_integer(groups) and groups >= 0, "PRICE_GROUPS")
    by_name = {sheet.name: sheet for sheet in sheets}
    summaries = answer["summary_sheets"]
    _require(
        isinstance(summaries, list)
        and all(isinstance(name, str) and name in by_name for name in summaries)
        and len(set(summaries)) == len(summaries),
        "SUMMARY_SHEET",
    )
    if kind == "NOT_INPUT":
        return Answer(kind, ())
    tables = answer["tables"]
    _require(isinstance(tables, list) and tables, "NO_TABLE")
    warnings = sheet_warnings(kind, expected_role, groups)
    unused: Counter[str] = Counter()
    checked = [
        read
        for table in tables
        if (read := _table(table, by_name, list(warnings), unused)) is not None
    ]
    built = tuple(table for table, _, _ in checked)
    _require(len({table["id"] for table in built}) == len(built), "SHEET_REPEATED")
    check_summaries(
        [(table, totals) for table, totals, _ in checked],
        [_summary(by_name[name]) for name in summaries],
    )
    left_out = {table["id"]: rows for table, _, rows in checked if rows}
    return Answer(kind, built, left_out, dict(sorted(unused.items())))
