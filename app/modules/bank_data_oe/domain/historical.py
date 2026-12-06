"""OE Historis rules, ports of the frontend's `historical-upload.ts` and
`publication.ts`. The table is the browser's reading (`SpreadsheetSheet`),
already shape-checked, as plain JSON."""

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.modules.procurement.domain.models import FUNGSI, match_fungsi

_PERIOD = re.compile(r"\d{4}")


class HistoricalRuleError(ValueError):
    def __init__(self, code: str, status: int = 422):
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Item:
    """An Item Pekerjaan that becomes a Referensi Historis on publication."""

    position: int
    description: str
    unit: str
    # Volume as printed, in `unit`; None when the cell is empty.
    volume: Decimal | None
    # Kelompok induk: the uraian of the row directly above it in the tree
    # (`parentId`); None without one, or when that uraian is blank.
    group: str | None
    material: Decimal | None
    services: Decimal | None
    location: str
    # The spreadsheet reader's labels on its row ("Perlu dicek"): code, reason.
    checks: tuple[tuple[str, str], ...] = ()


def _printed(cell: dict[str, Any] | None) -> str | None:
    if not cell or cell.get("state") != "VALUE" or cell.get("value") is None:
        return None
    return cell["value"]


def _amount(cell: dict[str, Any] | None) -> Decimal | None:
    value = _printed(cell)
    return None if value is None else Decimal(value)


def group_of(uraian: str | None) -> str | None:
    """The Kelompok induk of an Item from the uraian of its parent row: None
    without a parent, or when that uraian is blank. Never matched."""
    return uraian if uraian and uraian.strip() else None


def items_of(sheet: dict[str, Any]) -> list[Item]:
    """Every Item Pekerjaan with a Satuan, its Volume, Kelompok induk, and
    Harga Satuan Material and Jasa as printed. Kelompok Pekerjaan carry no
    Satuan; an empty Volume or price stays None."""
    found = []
    # A parent is always an earlier row of the same table.
    uraian: dict[str, str] = {}
    for position, row in enumerate(sheet["rows"]):
        uraian[row["id"]] = row["description"]
        unit = (_printed(row.get("unit")) or "").strip()
        if row["kind"] != "ITEM" or not unit:
            continue
        unit_price = row.get("unitPrice") or {}
        cells = row.get("descriptionCells") or []
        parent = row.get("parentId")
        found.append(
            Item(
                position=position,
                description=row["description"],
                unit=unit,
                volume=_amount(row.get("volume")),
                group=group_of(None if parent is None else uraian.get(parent)),
                material=_amount(unit_price.get("material")),
                services=_amount(unit_price.get("services")),
                location=f"{sheet['name']} · "
                + (cells[0] if cells else f"baris {row['sourceRow']}"),
                checks=tuple(
                    (check["code"], check["reason"])
                    for check in row.get("checks") or ()
                ),
            )
        )
    return found


def kop_fungsi(heading: list[str] | None) -> str | None:
    """The Fungsi a kop names: a text cell that, trimmed, is exactly one of the
    15 Fungsi. None, or more than one, leaves it to the Evaluator."""
    named = {text.strip() for text in heading or ()} & set(FUNGSI)
    return next(iter(named)) if len(named) == 1 else None


def checked_metadata(function_name: str, period: str) -> tuple[str, str]:
    fungsi = match_fungsi(function_name)
    if fungsi is None:
        raise HistoricalRuleError("FUNGSI_UNKNOWN")
    if not isinstance(period, str) or not _PERIOD.fullmatch(period):
        raise HistoricalRuleError("INVALID_PERIOD")
    return fungsi, period


def require_publishable(
    status: str, function_name: str | None, period: str | None
) -> None:
    if status == "PUBLISHED":
        raise HistoricalRuleError("ALREADY_PUBLISHED", 409)
    if not function_name or not period:
        raise HistoricalRuleError("METADATA_REQUIRED")
    if status != "CONFIRMED":
        raise HistoricalRuleError("CONFIRMATION_REQUIRED")
