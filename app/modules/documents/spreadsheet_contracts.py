"""The shape of an OE or Rincian Penawaran table, as the browser or the
server's reader reads it.

Stage 1 of the spreadsheet reader (spec decision 12): the browser parses the
XLSX and sends its `SpreadsheetSheet` with the original file. The server
trusts that reading, so only its shape is checked here: types, bounds, cell
addresses, decimal text, and a tree whose parents come before their children.
The table is then kept as received. Keys stay as the browser names them.

In the server runtime the table comes from the server's reader
(`POST /api/spreadsheet-readings`) through the browser, with the checks a row
fails (`checks`) and the Harga Satuan it derived (`derived`); it is kept as
received too, and confirmation keeps both.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

MAX_ROWS = 20_000
# The longest decimal text of a figure.
DECIMAL_LENGTH = 80

Cell = Annotated[str, StringConstraints(pattern=r"^[A-Z]{1,3}[1-9][0-9]{0,6}$")]
DecimalText = Annotated[
    str, StringConstraints(max_length=DECIMAL_LENGTH, pattern=r"^[0-9]+(\.[0-9]+)?$")
]
Color = Annotated[str, StringConstraints(pattern=r"^#[0-9A-Fa-f]{3,8}$")]
State = Literal["VALUE", "BLANK", "UNAVAILABLE"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Appearance(_Strict):
    background: Color | None = None
    bold: bool | None = None
    underline: bool | None = None
    borderBottom: Literal["solid", "dotted"] | None = None


class NumberFormat(_Strict):
    decimalPlaces: Annotated[int, Field(ge=0, le=30)]
    zeroAsDash: bool


class Amount(_Strict):
    state: State
    value: DecimalText | None
    cell: Cell
    formula: Annotated[str, Field(max_length=8192)] | None = None
    format: NumberFormat | None = None
    appearance: Appearance | None = None
    # A Harga Satuan the server's reader worked out as Jumlah ÷ Volume.
    derived: bool | None = None

    @model_validator(mode="after")
    def _value_matches_state(self):
        if (self.state == "VALUE") != (self.value is not None):
            raise ValueError("value and state disagree")
        return self


class Check(_Strict):
    """A check of the server's reader the row fails: the review's "Perlu
    dicek" label and its short reason."""

    code: Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z_]{0,63}$")]
    reason: Annotated[str, Field(min_length=1, max_length=200)]


class Text(_Strict):
    state: State
    value: Annotated[str, Field(max_length=1000)] | None
    cell: Cell

    @model_validator(mode="after")
    def _value_matches_state(self):
        if (self.state == "VALUE") != (self.value is not None):
            raise ValueError("value and state disagree")
        return self


class NumberSource(_Strict):
    cell: Cell
    position: Literal["NO", "CHILD"]


class Bullet(_Strict):
    value: Literal["-"]
    cell: Cell


class UnitPrice(_Strict):
    material: Amount
    services: Amount


class Row(_Strict):
    id: Annotated[str, Field(min_length=1, max_length=400)]
    sourceRow: Annotated[int, Field(ge=1, le=1_000_000)]
    parentId: Annotated[str, Field(max_length=400)] | None = None
    level: Annotated[int, Field(ge=0, le=64)]
    number: Annotated[str, Field(max_length=100)]
    numberSource: NumberSource | None = None
    bullet: Bullet | None = None
    numberAppearance: Appearance | None = None
    description: Annotated[str, Field(max_length=20_000)]
    descriptionCells: Annotated[list[Cell], Field(max_length=64)]
    descriptionUnavailable: bool | None = None
    kind: Literal["CATEGORY", "ITEM", "NOTE", "SUBTOTAL", "TOTAL", "EMPTY"]
    appearance: Appearance | None = None
    scope: Literal["SPLIT", "COMBINED", "NONE"]
    material: Amount
    services: Amount
    combined: Amount | None = None
    unit: Text | None = None
    volume: Amount | None = None
    unitPrice: UnitPrice | None = None
    checks: Annotated[list[Check], Field(max_length=20)] | None = None


class Sheet(_Strict):
    id: Annotated[str, Field(min_length=1, max_length=300)]
    name: Annotated[str, Field(min_length=1, max_length=300)]
    sourceSheet: Annotated[str, Field(min_length=1, max_length=300)] | None = None
    # The text cells of an OE kop, above the table's title row, in reading order.
    heading: (
        Annotated[list[Annotated[str, Field(max_length=1000)]], Field(max_length=200)]
        | None
    ) = None
    rows: Annotated[list[Row], Field(min_length=1, max_length=MAX_ROWS)]
    warnings: Annotated[
        list[Annotated[str, Field(max_length=1000)]], Field(max_length=50)
    ]
    headerBackground: Color | None = None

    @model_validator(mode="after")
    def _tree(self):
        seen: set[str] = set()
        source_rows: set[int] = set()
        for row in self.rows:
            if row.id in seen or row.sourceRow in source_rows:
                raise ValueError("rows repeat")
            # A parent is always an earlier row of the same table.
            if row.parentId is not None and row.parentId not in seen:
                raise ValueError("parent is not an earlier row")
            if row.scope == "COMBINED" and row.combined is None:
                raise ValueError("combined amount missing")
            seen.add(row.id)
            source_rows.add(row.sourceRow)
        return self
