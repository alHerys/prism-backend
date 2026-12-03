"""The text of a workbook, row by row, for finding whose Rincian Penawaran it is.

A line is one row's text cells, left to right, joined by " | "; rows without
text are no lines. Sheets come in workbook order. Numbers are left out: a
Vendor's name is text. Formulas are never evaluated; a cached text result
counts as text.
"""

import io
import zipfile
from posixpath import join, normpath

from defusedxml import ElementTree

from ...documents.infrastructure.validation import DOC_REL_NS, SHEET_NS
from ...price_deviation.contracts import ValueStatus
from ...price_deviation.infrastructure.xlsx_parser import WorkbookSheet

NS = f"{{{SHEET_NS}}}"
REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
# Enough to find a name; a Rincian Penawaran rarely has more lines of text.
MAX_LINES = 5000
MAX_CELL = 500


def _text(node) -> str:
    return "".join(t.text or "" for t in node.iter(f"{NS}t"))


def _targets(archive: zipfile.ZipFile, kind: str) -> dict[str, str]:
    """The workbook's parts of relationship type `kind`, by relationship ID.
    Only worksheets and shared strings are read: the validator bounds those
    and leaves the rest of the file unopened."""
    rels = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    return {
        rel.get("Id", ""): normpath(join("xl", rel.get("Target", "")))
        if not (rel.get("Target") or "").startswith("/")
        else (rel.get("Target") or "").lstrip("/")
        for rel in rels.iter(f"{REL}Relationship")
        if rel.get("Type") == f"{DOC_REL_NS}/{kind}"
        and rel.get("TargetMode") != "External"
    }


def rows(content: bytes) -> list[list[str]]:
    """The text cells of each row with text, of an XLSX already validated; at
    most MAX_LINES rows."""
    found: list[list[str]] = []
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        names = set(archive.namelist())
        targets = _targets(archive, "worksheet")
        shared: list[str] = []
        strings = next(iter(_targets(archive, "sharedStrings").values()), None)
        if strings in names:
            root = ElementTree.fromstring(archive.read(strings))
            shared = [_text(item) for item in root.iter(f"{NS}si")]
        workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        for sheet in workbook.iter(f"{NS}sheet"):
            part = targets.get(sheet.get(f"{{{DOC_REL_NS}}}id", ""))
            if part not in names:
                continue
            root = ElementTree.fromstring(archive.read(part))
            for row in root.iter(f"{NS}row"):
                cells = [_cell(cell, shared) for cell in row.iter(f"{NS}c")]
                cells = [text for text in cells if text]
                if cells:
                    found.append(cells)
                    if len(found) >= MAX_LINES:
                        return found
    return found


def _cell(cell, shared: list[str]) -> str:
    kind = cell.get("t")
    if kind == "inlineStr":
        node = cell.find(f"{NS}is")
        text = _text(node) if node is not None else ""
    elif kind in ("s", "str"):
        value = cell.find(f"{NS}v")
        raw = (value.text or "") if value is not None else ""
        if kind == "str":
            text = raw
        else:
            text = shared[int(raw)] if raw.isdigit() and int(raw) < len(shared) else ""
    else:
        return ""
    return " ".join(text.split())[:MAX_CELL]


def sheet_text(
    sheets: tuple[WorkbookSheet, ...],
) -> tuple[list[str], list[list[str]]]:
    """The worksheet names and the rows of text, as `rows` gives them, of a
    workbook already read (an .xls)."""
    found: list[list[str]] = []
    for sheet in sheets:
        lines: dict[int, list[str]] = {}
        for cell in sheet.cells:
            text = " ".join((cell.text or "").split())[:MAX_CELL]
            if cell.status == ValueStatus.TEXT and text:
                lines.setdefault(cell.row, []).append(text)
        found.extend(lines.values())
    names = [sheet.name[:200] for sheet in sheets if sheet.name.strip()]
    return names, found[:MAX_LINES]


def line(row: list[str]) -> str:
    return " | ".join(row)
