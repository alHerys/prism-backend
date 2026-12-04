"""The answer a perfect reader would give for a synthetic workbook, built from
its key in the AI answer's shape (data-contracts §22.3).

Sent through the real reader it must come out right: that proves the key and
the workbook agree, at no cost (`uji-alat`), and it is the starting point the
tests change to make a reading wrong. A long sheet is read in parts; the key
answers each request of a reading as a perfect AI would, with the rows that
request shows (`answer_to`), and a repair as a perfect AI would: with the
lines it gave before, so a file wrong in itself keeps its label.
"""

from collections.abc import Container, Mapping
from typing import Any

from app.modules.extraction.spreadsheet.request import LINE_KINDS, asked
from app.modules.extraction.structured import StructuredRequest

from .book import Case, Table

_ROLES = (
    ("volume", "VOLUME"),
    ("unit", "UNIT"),
    ("price_material", "UNIT_PRICE_MATERIAL"),
    ("price_services", "UNIT_PRICE_SERVICES"),
    ("price_combined", "UNIT_PRICE_COMBINED"),
    ("amount_material", "AMOUNT_MATERIAL"),
    ("amount_services", "AMOUNT_SERVICES"),
    ("amount_combined", "AMOUNT_COMBINED"),
)
_LETTERS = {kind: letter for letter, kind in LINE_KINDS.items()}


def lines_of(table: Table, rows: Container[int] | None = None) -> str:
    """The table's rows as answer lines, those in `rows` only when given."""
    levels: dict[int, int] = {}
    out = []
    for row in table.rows:
        levels[row.row] = 0 if row.parent is None else levels[row.parent] + 1
        if rows is not None and row.row not in rows:
            continue
        pointed = "".join(f" {role}={cell}" for role, cell in row.pointed)
        out.append(f"{row.row} {_LETTERS[row.kind]}{levels[row.row]}{pointed}")
    return "\n".join(out)


def _table(table: Table, rows: Container[int] | None) -> dict[str, Any]:
    columns = table.columns
    numbers = columns.answered_numbers or (
        (columns.number,) if columns.number is not None else ()
    )
    roles = [{"column": c, "role": "NUMBER"} for c in numbers]
    roles += [
        {"column": c, "role": "DESCRIPTION"}
        for c in columns.description
        if c not in numbers
    ]
    roles += [
        {"column": getattr(columns, field), "role": role}
        for field, role in _ROLES
        if getattr(columns, field) is not None
    ]
    return {
        "sheet": table.sheet,
        "header_rows": list(table.header_rows),
        "columns": roles,
        "rows": lines_of(table, rows),
    }


def answer_of(
    case: Case, shown: Mapping[str, Container[int]] | None = None
) -> dict[str, Any]:
    """The whole answer; with `shown`, each table lists only the rows its
    sheet shows."""
    return {
        "document_kind": case.document_kind,
        "price_groups": 1,
        "summary_sheets": list(case.summary_sheets),
        "tables": [
            _table(table, shown[table.sheet] if shown is not None else None)
            for table in case.tables
        ],
    }


def answer_to(case: Case, request: StructuredRequest) -> dict[str, Any]:
    """The key's answer to one request of a reading: the whole answer for the
    rows the first request shows, the lines of a part's own rows, or the
    column roles and the lines of the rows a repair asks about."""
    question = asked(request.content)
    shown = {name: set(rows) for name, rows in question.rows.items()}
    if question.first:
        return answer_of(case, shown)
    ((sheet, rows),) = shown.items()
    (table,) = [t for t in case.tables if t.sheet == sheet]
    if question.repair:
        columns = _table(table, rows)["columns"]
        return {"columns": columns, "rows": lines_of(table, rows)}
    return {"rows": lines_of(table, rows)}
