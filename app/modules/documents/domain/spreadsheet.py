"""Review rules of an OE or Rincian Penawaran table, as the frontend applies them.

The table is the browser's reading of the XLSX (`SpreadsheetSheet` in the
frontend), kept as plain JSON. These functions are ports of
`modules/documents/domain/spreadsheet.ts`: which cells the Evaluator may
change, how a typed figure is checked, how changes are applied, and which
cells still hold up a confirmation. Nothing is calculated here; prices are
never derived from other cells.
"""

import copy
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

FIELDS = ("description", "material", "services", "combined")
MONEY_FIELDS = ("material", "services", "combined")
DESCRIPTION_LIMIT = 5000

# The page's `decimal()`: a non-negative decimal of at most 80 characters.
_DECIMAL = re.compile(r"(?:\d+(?:\.\d+)?|\.\d+)")


class SpreadsheetRuleError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Edit:
    row_id: str
    field: str
    value: str | None


def normalize(text: str) -> str:
    """The page's `normalize()`: no leading zeros, no trailing fraction zeros."""
    value = text.strip()
    value = re.sub(r"^\.", "0.", value)
    value = re.sub(r"^0+(?=\d)", "", value)
    value = re.sub(r"(\.\d*?)0+$", r"\1", value)
    return re.sub(r"\.$", "", value)


def is_decimal(text: Any) -> bool:
    return (
        isinstance(text, str)
        and len(text) <= 80
        and _DECIMAL.fullmatch(text.strip()) is not None
    )


def editable_fields(row: dict[str, Any]) -> tuple[str, ...]:
    if row["kind"] == "EMPTY":
        return ()
    if row["scope"] == "NONE":
        return ("description",)
    if row["scope"] == "COMBINED":
        return ("description", "combined")
    return ("description", "material", "services")


def validate_cell(row: dict[str, Any], field: str, value: Any) -> str | None:
    if field not in editable_fields(row):
        raise SpreadsheetRuleError("INVALID_CELL")
    if field == "description":
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > DESCRIPTION_LIMIT
        ):
            raise SpreadsheetRuleError("INVALID_VALUE")
        return value
    if value is None:
        return None
    if not is_decimal(value):
        raise SpreadsheetRuleError("INVALID_VALUE")
    return normalize(value)


def apply_edits(sheet: dict[str, Any], edits: list[Edit]) -> dict[str, Any]:
    """A copy of the table with the Evaluator's changes; the input stays as read."""
    result = copy.deepcopy(sheet)
    rows = {row["id"]: row for row in result["rows"]}
    seen: set[tuple[str, str]] = set()
    for edit in edits:
        row = rows.get(edit.row_id)
        key = (edit.row_id, edit.field)
        if row is None or key in seen:
            raise SpreadsheetRuleError("INVALID_CELL")
        seen.add(key)
        value = validate_cell(row, edit.field, edit.value)
        if edit.field == "description":
            row["description"] = value
            row["descriptionUnavailable"] = False
        else:
            row[edit.field] = {
                **row[edit.field],
                "state": "BLANK" if value is None else "VALUE",
                "value": value,
            }
    return result


def unresolved(sheet: dict[str, Any]) -> list[tuple[str, str]]:
    """Cells that are not available yet: (row id, field), in table order."""
    found = []
    for row in sheet["rows"]:
        for field in editable_fields(row):
            if field == "description":
                if row.get("descriptionUnavailable") or not row["description"].strip():
                    found.append((row["id"], field))
            elif (row.get(field) or {}).get("state") == "UNAVAILABLE":
                found.append((row["id"], field))
    return found


def merged_edits(previous: list[Edit], latest: list[Edit]) -> list[Edit]:
    """Every cell the Evaluator changed, with its latest value. Applying these
    to the candidate gives the same table as applying each save in turn."""
    cells = {(e.row_id, e.field): e for e in previous}
    for edit in latest:
        cells[(edit.row_id, edit.field)] = Edit(
            edit.row_id,
            edit.field,
            edit.value
            if edit.field == "description" or edit.value is None
            # Stored as the table shows it after the change.
            else normalize(edit.value),
        )
    return list(cells.values())


def amount(cell: dict[str, Any] | None) -> Decimal | None:
    """A figure of the confirmed table, or None when blank or not available."""
    if not cell or cell.get("state") != "VALUE" or cell.get("value") is None:
        return None
    return Decimal(cell["value"])
