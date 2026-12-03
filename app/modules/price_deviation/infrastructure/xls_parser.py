"""An Excel 97-2003 (.xls) workbook as `WorkbookSheet`s, the shape the OOXML
reader gives, so both go to the same spreadsheet reader.

xlrd opens it (`open_xls`, within the structural limits): only the BIFF
records of its workbook stream are read. Macro and chart sheets are skipped,
the VBA project is never read, no formula is evaluated and no link is opened.
A formula cell carries its stored result only: BIFF keeps the formula in a
compiled form that is not turned back into text, so `formula` is None.

A number is a stored double, written as its shortest decimal and then shown
as Excel shows it (`shown_number`); a text is the text. Empty and formatted
empty cells are left out.
"""

from decimal import Decimal

import xlrd

from ...documents.infrastructure.validation import open_xls
from ..contracts import ValueStatus, WorkbookParseError
from .parser_limits import ParserLimits
from .xlsx_parser import (
    Budget,
    WorkbookCell,
    WorkbookSheet,
    column_name,
    number_format_kind,
    shown_number,
)

_STATUS = {
    xlrd.XL_CELL_TEXT: ValueStatus.TEXT,
    xlrd.XL_CELL_NUMBER: ValueStatus.NUMERIC,
    xlrd.XL_CELL_DATE: ValueStatus.NUMERIC,
    xlrd.XL_CELL_BOOLEAN: ValueStatus.BOOLEAN,
    xlrd.XL_CELL_ERROR: ValueStatus.ERROR,
}


def _range(first_row: int, last_row: int, first_column: int, last_column: int) -> str:
    # xlrd's ends are exclusive and from 0.
    start = f"{column_name(first_column + 1)}{first_row + 1}"
    end = f"{column_name(last_column)}{last_row}"
    return start if start == end else f"{start}:{end}"


def _formats(book: xlrd.book.Book) -> list[str]:
    """The number format kind of each XF, by index."""
    kinds = []
    for xf in book.xf_list:
        shown = book.format_map.get(xf.format_key)
        code = shown.format_str if shown is not None else None
        kinds.append(number_format_kind(xf.format_key, code or None))
    return kinds


def xls_workbook(
    content: bytes, limits: ParserLimits | None = None
) -> tuple[WorkbookSheet, ...]:
    """Every worksheet with its cells that hold something, in workbook order.
    A file that cannot be opened raises the structural validator's
    DocumentError; a text over the parser's limits, WorkbookParseError."""
    limits = limits or ParserLimits()
    book = open_xls(content, limits.structural)
    try:
        return _sheets(book, Budget(limits), limits)
    except WorkbookParseError:
        raise
    except Exception as exc:
        # Opened, yet unexpected inside; the text may quote the file.
        raise WorkbookParseError("DOCUMENT_UNREADABLE") from exc


def _sheets(
    book: xlrd.book.Book, budget: Budget, limits: ParserLimits
) -> tuple[WorkbookSheet, ...]:
    formats = _formats(book)
    sheets = []
    for sheet in book.sheets():
        name = budget.value(sheet.name)
        cells = []
        hidden_rows = set()
        for r in range(sheet.nrows):
            found = False
            for c, kind in enumerate(sheet.row_types(r)):
                status = _STATUS.get(kind)
                if status is None:
                    continue
                raw = sheet.cell_value(r, c)
                text = number = None
                if status == ValueStatus.TEXT:
                    if not str(raw).strip():
                        continue
                    text = budget.value(str(raw))
                elif status == ValueStatus.NUMERIC:
                    number = shown_number(Decimal(repr(float(raw))))
                    text = str(number)
                index = sheet.cell_xf_index(r, c)
                cell = WorkbookCell(
                    coordinate=f"{column_name(c + 1)}{r + 1}",
                    row=r + 1,
                    column=c + 1,
                    status=status,
                    text=text,
                    number=number,
                    # BIFF keeps a formula compiled; its text is not read.
                    formula=None,
                    number_format=formats[index] if index < len(formats) else "plain",
                )
                budget.evidence += budget.size(cell)
                budget.check(budget.evidence, limits.evidence_bytes)
                cells.append(cell)
                found = True
            info = sheet.rowinfo_map.get(r)
            if found and info is not None and info.hidden:
                hidden_rows.add(r + 1)
        budget.merges += len(sheet.merged_cells)
        budget.check(budget.merges, limits.merged_ranges)
        used_columns = {cell.column for cell in cells}
        sheets.append(
            WorkbookSheet(
                name,
                sheet.visibility != 0,
                tuple(cells),
                tuple(_range(*ref) for ref in sheet.merged_cells),
                frozenset(hidden_rows),
                frozenset(
                    c + 1
                    for c, info in sheet.colinfo_map.items()
                    if info.hidden and c + 1 in used_columns
                ),
            )
        )
    return tuple(sheets)
