"""A small XLSX writer for the synthetic accuracy set.

Enough of SpreadsheetML for the reader and for Excel to open the files: shared
strings, a fixed set of number formats, formulas with their stored results,
merged cells, hidden sheets, rows and columns, column widths, and formatted
empty rows.
"""

import io
import re
import zipfile
from dataclasses import dataclass, field
from decimal import Decimal
from xml.sax.saxutils import escape, quoteattr

from app.modules.documents.infrastructure.validation import (
    CT_NS,
    DOC_REL_NS,
    REL_NS,
    SHEET_NS,
    WORKBOOK_TYPE,
    WORKSHEET_TYPE,
)

STYLES_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"
STRINGS_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"
)

# Cell styles, by index into cellXfs below.
PLAIN = 0
MONEY = 1  # accounting, two decimals, "-" for zero (as the OE)
MONEY0 = 2  # accounting, no decimals, "-" for zero (as a Penawaran)
RUPIAH = 3  # "Rp" #,##0
THOUSANDS = 4  # #,##0
DECIMALS = 5  # #,##0.00
PERCENT = 6
DATE = 7
BOLD = 8
BORDER = 9  # a thin box and nothing else: the formatted empty rows

_STYLES = (
    '<numFmts count="3">'
    '<numFmt numFmtId="164" formatCode="_(* #,##0.00_);_(* \\(#,##0.00\\);'
    '_(* &quot;-&quot;??_);_(@_)"/>'
    '<numFmt numFmtId="165" formatCode="_(* #,##0_);_(* \\(#,##0\\);'
    '_(* &quot;-&quot;_);_(@_)"/>'
    '<numFmt numFmtId="166" formatCode="&quot;Rp&quot;\\ #,##0"/>'
    "</numFmts>"
    '<fonts count="2"><font><sz val="9"/><name val="Arial"/></font>'
    '<font><b/><sz val="9"/><name val="Arial"/></font></fonts>'
    '<fills count="2"><fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill></fills>'
    '<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border>'
    '<border><left style="thin"/><right style="thin"/><top style="thin"/>'
    '<bottom style="thin"/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>'
    "</cellStyleXfs>"
    '<cellXfs count="10">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" '
    'applyNumberFormat="1"/>'
    '<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" '
    'applyNumberFormat="1"/>'
    '<xf numFmtId="166" fontId="0" fillId="0" borderId="0" xfId="0" '
    'applyNumberFormat="1"/>'
    '<xf numFmtId="3" fontId="0" fillId="0" borderId="0" xfId="0" '
    'applyNumberFormat="1"/>'
    '<xf numFmtId="4" fontId="0" fillId="0" borderId="0" xfId="0" '
    'applyNumberFormat="1"/>'
    '<xf numFmtId="9" fontId="0" fillId="0" borderId="0" xfId="0" '
    'applyNumberFormat="1"/>'
    '<xf numFmtId="14" fontId="0" fillId="0" borderId="0" xfId="0" '
    'applyNumberFormat="1"/>'
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" '
    'applyBorder="1"/>'
    "</cellXfs>"
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/>'
    "</cellStyles>"
)

_REF = re.compile(r"([A-Z]{1,3})([1-9][0-9]*)")


def column_number(letters: str) -> int:
    number = 0
    for char in letters:
        number = number * 26 + ord(char) - 64
    return number


def column_letters(number: int) -> str:
    letters = ""
    while number:
        number, rest = divmod(number - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def split_ref(ref: str) -> tuple[int, int]:
    match = _REF.fullmatch(ref)
    if match is None:
        raise ValueError(f"not a cell address: {ref}")
    return int(match.group(2)), column_number(match.group(1))


@dataclass
class _Cell:
    kind: str  # "s" shared text, "n" number, "str" formula text, "" styled empty
    value: str | None
    formula: str | None
    style: int


@dataclass
class Sheet:
    name: str
    state: str | None = None  # "hidden" for a hidden sheet
    cells: dict[tuple[int, int], _Cell] = field(default_factory=dict)
    hidden_rows: set[int] = field(default_factory=set)
    hidden_columns: set[int] = field(default_factory=set)
    widths: dict[int, float] = field(default_factory=dict)
    merged: list[str] = field(default_factory=list)
    row_styles: dict[int, int] = field(default_factory=dict)

    def text(self, ref: str, value: str, style: int = PLAIN) -> None:
        self.cells[split_ref(ref)] = _Cell("s", value, None, style)

    def number(
        self,
        ref: str,
        value: Decimal | int | str | None,
        style: int = PLAIN,
        formula: str | None = None,
    ) -> None:
        """A number cell. `value` is what is stored; a string is written as it
        is, so a double's leftovers (87.114000000000004) can be stored. None
        with a formula is a formula without a stored result."""
        if isinstance(value, Decimal):
            value = format(value, "f")
        elif value is not None:
            value = str(value)
        self.cells[split_ref(ref)] = _Cell("n", value, formula, style)

    def formula_text(self, ref: str, formula: str, result: str) -> None:
        self.cells[split_ref(ref)] = _Cell("str", result, formula, PLAIN)

    def styled(self, ref: str, style: int) -> None:
        self.cells[split_ref(ref)] = _Cell("", None, None, style)

    def merge(self, cells: str) -> None:
        self.merged.append(cells)

    def width(self, letters: str, width: float) -> None:
        self.widths[column_number(letters)] = width


def _cell_xml(ref: str, cell: _Cell, strings: dict[str, int]) -> str:
    style = f' s="{cell.style}"' if cell.style else ""
    if cell.kind == "s":
        assert cell.value is not None
        index = strings.setdefault(cell.value, len(strings))
        return f'<c r="{ref}"{style} t="s"><v>{index}</v></c>'
    formula = f"<f>{escape(cell.formula)}</f>" if cell.formula is not None else ""
    if cell.kind == "str":
        assert cell.value is not None
        return f'<c r="{ref}" t="str">{formula}<v>{escape(cell.value)}</v></c>'
    value = f"<v>{cell.value}</v>" if cell.value is not None else ""
    return f'<c r="{ref}"{style}>{formula}{value}</c>'


def _sheet_xml(sheet: Sheet, strings: dict[str, int]) -> str:
    columns = sorted(set(sheet.widths) | sheet.hidden_columns)
    cols = "".join(
        f'<col min="{c}" max="{c}" width="{sheet.widths.get(c, 9)}" customWidth="1"'
        + (' hidden="1"' if c in sheet.hidden_columns else "")
        + "/>"
        for c in columns
    )
    rows: dict[int, list[tuple[int, _Cell]]] = {}
    for (row, column), cell in sheet.cells.items():
        rows.setdefault(row, []).append((column, cell))
    for row in sheet.row_styles:
        rows.setdefault(row, [])
    lines = []
    for row in sorted(rows):
        attributes = ""
        if row in sheet.row_styles:
            attributes += f' s="{sheet.row_styles[row]}" customFormat="1"'
        if row in sheet.hidden_rows:
            attributes += ' hidden="1"'
        cells = "".join(
            _cell_xml(f"{column_letters(column)}{row}", cell, strings)
            for column, cell in sorted(rows[row], key=lambda entry: entry[0])
        )
        lines.append(f'<row r="{row}"{attributes}>{cells}</row>')
    body = f"<cols>{cols}</cols>" if cols else ""
    body += f"<sheetData>{''.join(lines)}</sheetData>"
    if sheet.merged:
        body += (
            f'<mergeCells count="{len(sheet.merged)}">'
            + "".join(f'<mergeCell ref="{ref}"/>' for ref in sheet.merged)
            + "</mergeCells>"
        )
    return f'<worksheet xmlns="{SHEET_NS}">{body}</worksheet>'


def workbook(*sheets: Sheet) -> bytes:
    strings: dict[str, int] = {}
    parts: dict[str, str] = {}
    overrides = [
        f'<Override PartName="/xl/workbook.xml" ContentType="{WORKBOOK_TYPE}"/>',
        f'<Override PartName="/xl/styles.xml" ContentType="{STYLES_TYPE}"/>',
        f'<Override PartName="/xl/sharedStrings.xml" ContentType="{STRINGS_TYPE}"/>',
    ]
    relations, entries = [], []
    for index, sheet in enumerate(sheets, start=1):
        part = f"worksheets/sheet{index}.xml"
        overrides.append(
            f'<Override PartName="/xl/{part}" ContentType="{WORKSHEET_TYPE}"/>'
        )
        relations.append(
            f'<Relationship Id="rId{index}" Type="{DOC_REL_NS}/worksheet" '
            f'Target="{part}"/>'
        )
        state = f' state="{sheet.state}"' if sheet.state else ""
        entries.append(
            f'<sheet name={quoteattr(sheet.name)} sheetId="{index}"{state} '
            f'r:id="rId{index}"/>'
        )
        parts[f"xl/{part}"] = _sheet_xml(sheet, strings)
    count = len(sheets)
    relations.append(
        f'<Relationship Id="rId{count + 1}" Type="{DOC_REL_NS}/styles" '
        'Target="styles.xml"/>'
    )
    relations.append(
        f'<Relationship Id="rId{count + 2}" Type="{DOC_REL_NS}/sharedStrings" '
        'Target="sharedStrings.xml"/>'
    )
    shared = "".join(
        f'<si><t xml:space="preserve">{escape(text)}</t></si>' for text in strings
    )
    parts |= {
        "[Content_Types].xml": (
            f'<Types xmlns="{CT_NS}">'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f"{''.join(overrides)}</Types>"
        ),
        "_rels/.rels": (
            f'<Relationships xmlns="{REL_NS}"><Relationship Id="rId1" '
            f'Type="{DOC_REL_NS}/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ),
        "xl/workbook.xml": (
            f'<workbook xmlns="{SHEET_NS}" xmlns:r="{DOC_REL_NS}"><sheets>'
            + "".join(entries)
            + "</sheets></workbook>"
        ),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{REL_NS}">{"".join(relations)}</Relationships>'
        ),
        "xl/styles.xml": f'<styleSheet xmlns="{SHEET_NS}">{_STYLES}</styleSheet>',
        "xl/sharedStrings.xml": (
            f'<sst xmlns="{SHEET_NS}" count="{len(strings)}" '
            f'uniqueCount="{len(strings)}">{shared}</sst>'
        ),
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, value in parts.items():
            archive.writestr(name, '<?xml version="1.0" encoding="UTF-8"?>\n' + value)
    return output.getvalue()
