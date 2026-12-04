"""The answer key of a synthetic workbook, and the writer that keeps it.

A `Detail` writes one detail table row by row and records, for every row it
writes, what a correct reading gives: its kind, its parent, and its figures as
they stand in the cells (a deliberate miscalculation stays as written). The
key never comes from the reader: it is what the writer put in the file.

Kinds are the AI answer's (`GROUP`, `ITEM`, `DETAIL`, `SUBTOTAL`, `TOTAL`,
`NOTE`); a row the key does not list is outside the table (kop, blank).
"""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal

from . import xlsx

FIGURES = (
    "material",
    "services",
    "combined",
    "volume",
    "unit_price_material",
    "unit_price_services",
)


@dataclass(frozen=True)
class Expected:
    """One row of a detail table as a correct reading gives it."""

    row: int
    kind: str
    parent: int | None
    # Figure → its value in the cell; None where the cell gives none. Only
    # the figures named here are compared.
    figures: dict[str, Decimal | None] = field(default_factory=dict)
    unit: str | None = None
    # The file gives the amount only: a unit price worked out as amount ÷
    # volume is as right as a blank one.
    derived_price: bool = False
    # Role → cell, where the row's figure or text is not in its role's column
    # (a TOTAL printed under another column): what a reading must point to.
    pointed: tuple[tuple[str, str], ...] = ()
    # The number written for the row; None where it has none (or "-").
    number: str | None = None


@dataclass(frozen=True)
class Table:
    sheet: str
    header_rows: tuple[int, ...]
    columns: Columns
    rows: tuple[Expected, ...]


@dataclass(frozen=True)
class Label:
    """A "Perlu dicek" label a correct reading must carry: an error written in
    the file, or a hidden priced row. Found when one of `rows` carries a failed
    check, or, with `sheet_warning`, when the sheet has a warning. `also` are
    rows that may carry a label that follows from the same error."""

    sheet: str
    check: str
    rows: tuple[int, ...] = ()
    sheet_warning: bool = False
    also: tuple[int, ...] = ()


@dataclass(frozen=True)
class Case:
    name: str
    # What this file tries, in a few words.
    about: str
    content: bytes
    document_kind: str
    # Where the Evaluator puts it: OE, VENDOR_BID or None.
    role: str | None
    # Detail tables, in workbook order.
    tables: tuple[Table, ...]
    summary_sheets: tuple[str, ...] = ()
    labels: tuple[Label, ...] = ()
    # Material and Jasa are easy to take for each other here.
    swap_risk: bool = False
    # The other file of an OE and Rincian Penawaran pair of one Pengadaan:
    # every priced Item of the one must pair with the other (Harga Timpang).
    pair: str | None = None

    @property
    def rows(self) -> int:
        return sum(len(table.rows) for table in self.tables)


@dataclass(frozen=True)
class Columns:
    """Where a detail table keeps each role. `description` holds one column
    per depth; a row writes its text in the column of its depth, the last one
    for anything deeper. `numbers`, when given, does the same for the number,
    which then moves right with depth (into the description column of shallow
    rows, as in Pertamina's OE and Rincian Penawaran). `answered_numbers` are
    the columns the key answers as NUMBER when not `number` alone; a text in
    one of them is pointed to as DESCRIPTION."""

    description: tuple[str, ...]
    volume: str
    unit: str
    number: str | None = None
    numbers: tuple[str, ...] = ()
    answered_numbers: tuple[str, ...] = ()
    price_material: str | None = None
    price_services: str | None = None
    price_combined: str | None = None
    amount_material: str | None = None
    amount_services: str | None = None
    amount_combined: str | None = None

    @property
    def split(self) -> bool:
        return self.amount_material is not None


SIDES = ("material", "services")


def rupiah_text(value: Decimal, *, english: bool = False, prefix: str = "Rp ") -> str:
    """A figure typed by hand: `Rp 1.250.000,00`, or `1,250,000.00`."""
    whole, _, fraction = format(value.quantize(Decimal("0.01")), "f").partition(".")
    groups = []
    while whole:
        groups.insert(0, whole[-3:])
        whole = whole[:-3]
    thousands, mark = (",", ".") if english else (".", ",")
    text = thousands.join(groups) + (mark + fraction if fraction != "00" else "")
    return prefix + text


class Detail:
    """Writes one detail table down a sheet and keeps its answer key."""

    def __init__(
        self,
        sheet: xlsx.Sheet,
        columns: Columns,
        first_row: int,
        *,
        header_rows: tuple[int, ...],
        money: int = xlsx.MONEY,
        volume_style: int = xlsx.DECIMALS,
        typed: Callable[[Decimal], str] | None = None,
    ):
        self.sheet = sheet
        self.columns = columns
        self.row = first_row
        self.header_rows = header_rows
        self.money = money
        self.volume_style = volume_style
        # Figures typed as text instead of numbers.
        self.typed = typed
        self.rows: list[Expected] = []
        self.labels: list[Label] = []
        self._groups: list[int] = []
        self._last_item: int | None = None
        # Row → its amounts, for the subtotals and totals.
        self._amounts: dict[int, dict[str, Decimal | None]] = {}
        self._parents: dict[int, int | None] = {}
        # Description columns the table writes in.
        self._written: set[str] = set()
        # The number and the text column of the row being written.
        self._number_text: str | None = None
        self._text_column: str | None = None

    # --- writing cells -----------------------------------------------------

    def _at(self, column: str | None) -> str:
        assert column is not None
        return f"{column}{self.row}"

    def _describe(self, text: str, depth: int, column: str | None = None) -> None:
        if column is None:
            column = self.columns.description[
                min(depth, len(self.columns.description) - 1)
            ]
        if column in self.columns.description:
            self._written.add(column)
        self._text_column = column
        self.sheet.text(self._at(column), text)

    def _number(self, text: str | None, depth: int = 0) -> None:
        columns = self.columns
        column = (
            columns.numbers[min(depth, len(columns.numbers) - 1)]
            if columns.numbers
            else columns.number
        )
        if text is not None and column is not None:
            self.sheet.text(self._at(column), text)
            self._number_text = None if text == "-" else text

    def _figure(
        self,
        column: str | None,
        value: Decimal | None,
        style: int,
        formula: str | None = None,
    ) -> None:
        if column is None or value is None:
            return
        if self.typed is not None:
            self.sheet.text(self._at(column), self.typed(value))
        else:
            self.sheet.number(self._at(column), value, style, formula)

    def _pointed(self, text_column: str | None) -> tuple[tuple[str, str], ...]:
        """DESCRIPTION pointed to, when a text is outside the description
        columns."""
        if text_column is None or text_column in self.columns.description:
            return ()
        return (("DESCRIPTION", f"{text_column}{self.row}"),)

    def _record(self, kind: str, parent: int | None, **extra) -> int:
        row = self.row
        if self._text_column in self.columns.answered_numbers and not any(
            role == "DESCRIPTION" for role, _ in extra.get("pointed", ())
        ):
            extra["pointed"] = (
                ("DESCRIPTION", f"{self._text_column}{row}"),
                *extra.get("pointed", ()),
            )
        number, self._number_text, self._text_column = self._number_text, None, None
        self.rows.append(Expected(row, kind, parent, number=number, **extra))
        self._parents[row] = parent
        self.row += 1
        return row

    def _depth(self, parent: int | None) -> int:
        depth = 0
        while parent is not None:
            depth += 1
            parent = self._parents[parent]
        return depth

    # --- rows --------------------------------------------------------------

    def skip(self, rows: int = 1) -> None:
        self.row += rows

    def group(self, text: str, number: str | None = None, depth: int = 0) -> int:
        """A Kelompok Pekerjaan heading at `depth` (0 = Bab)."""
        parent = self._groups[depth - 1] if depth else None
        self._number(number, depth)
        self._describe(text, depth)
        row = self._record("GROUP", parent)
        self._groups = self._groups[:depth] + [row]
        self._last_item = None
        return row

    def end_group(self) -> None:
        """Closes the innermost open group: the next item belongs to the one
        around it."""
        self._groups = self._groups[:-1]
        self._last_item = None

    def item(
        self,
        text: str,
        volume: Decimal | int | str | None,
        unit: str | None,
        material: Decimal | int | str | None = None,
        services: Decimal | int | str | None = None,
        *,
        combined: Decimal | int | str | None = None,
        number: str | None = None,
        under: int | None = None,
        hidden: bool = False,
        written: dict[str, Decimal] | None = None,
        stored_volume: str | None = None,
        rounded: bool = False,
    ) -> int:
        """An Item Pekerjaan under the open group, or under the item `under`
        as a part of its work. `material`, `services` and `combined` are unit
        prices; the amounts are volume × price, written as a formula with its
        result (or typed when the table types figures).
        `written` types these amounts instead; one that is not volume × price
        is a miscalculation in the file, and the key expects its label.
        `stored_volume` is the volume as a double stores it. `rounded` rounds
        each amount to whole Rupiah, as ROUND(…, 0)."""
        columns = self.columns
        volume = None if volume is None else Decimal(volume)
        prices = {
            "material": None if material is None else Decimal(material),
            "services": None if services is None else Decimal(services),
            "combined": None if combined is None else Decimal(combined),
        }
        parent = under
        if parent is None:
            parent = self._groups[-1] if self._groups else None
        self._number(number, self._depth(parent))
        self._describe(text, self._depth(parent))
        if volume is not None:
            if stored_volume is not None and self.typed is None:
                self.sheet.number(
                    self._at(columns.volume), stored_volume, self.volume_style
                )
            elif self.typed is not None:
                self.sheet.text(
                    self._at(columns.volume), format(volume, "f").replace(".", ",")
                )
            else:
                self.sheet.number(self._at(columns.volume), volume, self.volume_style)
        if unit is not None:
            self.sheet.text(self._at(columns.unit), unit)
        sides = SIDES if columns.split else ("combined",)
        figures: dict[str, Decimal | None] = {"volume": volume}
        amounts: dict[str, Decimal | None] = {}
        derived = False
        # Sides whose written amount is not volume × price.
        miscalculated: list[str] = []
        for side in sides:
            price_column = getattr(columns, f"price_{side}")
            amount_column = getattr(columns, f"amount_{side}")
            price = prices[side]
            if price_column is not None:
                self._figure(price_column, price, self.money)
                if side != "combined":
                    figures[f"unit_price_{side}"] = price
            amount = None
            if price is not None and volume is not None:
                amount = volume * price
                if rounded:
                    amount = amount.quantize(Decimal(1), ROUND_HALF_UP)
            formula = None
            if price_column is not None and amount is not None:
                formula = f"{columns.volume}{self.row}*{price_column}{self.row}"
                if rounded:
                    formula = f"ROUND({formula},0)"
            if written is not None and side in written:
                typed = Decimal(written[side])
                if amount is not None and typed != amount:
                    miscalculated.append(side)
                amount, formula = typed, None
            self._figure(amount_column, amount, self.money, formula)
            amounts[side] = amount
            figures[side] = amount
            if amount is not None and (price_column is None or price is None):
                derived = True
        row = self._record(
            "ITEM",
            parent,
            figures=figures,
            unit=unit,
            derived_price=derived,
        )
        self._amounts[row] = amounts
        self._last_item = row
        if hidden:
            self.sheet.hidden_rows.add(row)
            self.labels.append(Label(self.sheet.name, "HIDDEN_ROW", (row,)))
        for side in miscalculated:
            check = f"{side.upper()}_AMOUNT"
            self.labels.append(Label(self.sheet.name, check, (row,)))
        if any(value is not None for value in amounts.values()) and (
            volume is None or unit is None
        ):
            missing = "VOLUME_MISSING" if volume is None else "UNIT_MISSING"
            self.labels.append(Label(self.sheet.name, missing, (row,)))
        return row

    def detail(self, text: str, number: str | None = None) -> int:
        """A Keterangan Pekerjaan line of the item above (or the group, when
        no item came since)."""
        parent = self._last_item
        if parent is None:
            parent = self._groups[-1] if self._groups else None
        self._number(number, self._depth(parent))
        self._describe(text, self._depth(parent))
        return self._record("DETAIL", parent)

    def sum_of(self, rows: list[int], side: str) -> Decimal | None:
        values = [self._amounts[r].get(side) for r in rows if r in self._amounts]
        values = [v for v in values if v is not None]
        return sum(values, Decimal(0)) if values else None

    def items_under(self, group: int) -> list[int]:
        """The items anywhere under `group`."""
        found = []
        for row in self._amounts:
            parent = self._parents[row]
            while parent is not None and parent != group:
                parent = self._parents[parent]
            if parent == group and self.rows_by_row[row].kind == "ITEM":
                found.append(row)
        return sorted(found)

    @property
    def rows_by_row(self) -> dict[int, Expected]:
        return {expected.row: expected for expected in self.rows}

    def _write_sum(
        self,
        kind: str,
        parent: int | None,
        text: str,
        rows: list[int],
        *,
        formula: Callable[[str], str],
        written: dict[str, Decimal] | None,
        text_column: str | None,
    ) -> int:
        pointed = self._pointed(text_column)
        self._describe(text, 0, text_column)
        sides = SIDES if self.columns.split else ("combined",)
        figures: dict[str, Decimal | None] = {}
        amounts: dict[str, Decimal | None] = {}
        for side in sides:
            column = getattr(self.columns, f"amount_{side}")
            amount = self.sum_of(rows, side)
            cell_formula: str | None = formula(column) if column else None
            if written is not None and side in written:
                amount, cell_formula = Decimal(written[side]), None
            self._figure(column, amount, self.money, cell_formula)
            figures[side] = amount
            amounts[side] = amount
        row = self._record(kind, parent, figures=figures, pointed=pointed)
        self._amounts[row] = amounts
        return row

    def subtotal(
        self,
        text: str,
        group: int,
        *,
        written: dict[str, Decimal] | None = None,
        text_column: str | None = None,
    ) -> int:
        """The SUBTOTAL of `group`: the sum of its items."""
        items = self.items_under(group)
        first, last = group, self.row - 1
        row = self._write_sum(
            "SUBTOTAL",
            group,
            text,
            items,
            formula=lambda c: f"SUM({c}{first}:{c}{last})",
            written=written,
            text_column=text_column,
        )
        if written is not None:
            self.labels.append(Label(self.sheet.name, "GROUP_TOTAL", (group, row)))
        self._groups = []
        self._last_item = None
        return row

    def total(
        self,
        text: str,
        of: list[int],
        *,
        written: dict[str, Decimal] | None = None,
        text_column: str | None = None,
    ) -> int:
        """A TOTAL row: the sum of the rows `of` (subtotals, or items)."""
        row = self._write_sum(
            "TOTAL",
            None,
            text,
            of,
            formula=lambda c: "+".join(f"{c}{r}" for r in of),
            written=written,
            text_column=text_column,
        )
        if written is not None:
            self.labels.append(
                Label(self.sheet.name, "GRAND_TOTAL", (row,), sheet_warning=True)
            )
        # A wrong subtotal may also show at the total that sums it.
        self.labels = [
            replace(label, also=(*label.also, row))
            if label.check == "GROUP_TOTAL"
            else label
            for label in self.labels
        ]
        self._groups = []
        self._last_item = None
        return row

    def combined_total(self, text: str, of: int, column: str, text_column: str) -> int:
        """One figure, Material plus Jasa of the TOTAL row `of`, printed in
        `column` with its text in `text_column`: a TOTAL a reading must point
        to as one combined figure."""
        amounts = self._amounts[of]
        value = sum((v for v in amounts.values() if v is not None), Decimal(0))
        pointed = (
            *self._pointed(text_column),
            ("AMOUNT_COMBINED", self._at(column)),
        )
        self.sheet.text(self._at(text_column), text)
        material, services = self.columns.amount_material, self.columns.amount_services
        self.sheet.number(
            self._at(column), value, self.money, f"{material}{of}+{services}{of}"
        )
        return self._record("TOTAL", None, figures={"combined": value}, pointed=pointed)

    def note(self, text: str, column: str | None = None) -> int:
        """A note, an amount in words or a signature line under the table."""
        pointed = self._pointed(column)
        self._describe(text, 0, column)
        return self._record("NOTE", None, pointed=pointed)

    def table(self) -> Table:
        """The key of the table; its description columns are those it wrote in."""
        written = (c for c in self.columns.description if c in self._written)
        used = tuple(dict.fromkeys(written))
        columns = replace(self.columns, description=used)
        return Table(self.sheet.name, self.header_rows, columns, tuple(self.rows))
