"""Read OOXML lexemes directly. No formulas, links, float or provider execution."""

import io
import re
import zipfile
from dataclasses import dataclass, fields, is_dataclass
from decimal import (
    ROUND_HALF_UP,
    Decimal,
    DecimalException,
    InvalidOperation,
    localcontext,
)
from hashlib import sha256

from defusedxml import ElementTree

from ...documents.contracts import DocumentError
from ...documents.infrastructure.validation import (
    DOC_REL_NS,
    SHEET_NS,
    _coordinate,
    _internal_target,
    validate_content,
)
from ..contracts import (
    CellEvidence,
    ItemComponentCandidate,
    PriceColumn,
    PriceGroup,
    RowNotice,
    SheetCandidates,
    ValueStatus,
    WorkbookCandidates,
    WorkbookParseError,
)
from ..domain.models import Category
from .parser_limits import ParserLimits

PARSER_VERSION = "pd-xlsx-xml-v1"
NS = f"{{{SHEET_NS}}}"
NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
CODE = re.compile(r"(?:[0-9]+(?:\.[0-9]+)*|[A-Z]+[0-9]+(?:[.-][0-9]+)*)\Z", re.I)


def norm(value):
    return " ".join((value or "").casefold().split())


def identity(*parts):
    return sha256("\x00".join(map(str, parts)).encode()).hexdigest()[:32]


class UnsupportedLayout(Exception):
    """Internal control flow for conflicting semantic header evidence."""


class Budget:
    def __init__(self, limits):
        self.limits = limits
        self.text = self.shared = self.evidence = self.merges = (
            self.header_comparisons
        ) = 0

    def header_compare(self):
        self.header_comparisons += 1
        self.check(self.header_comparisons, self.limits.header_comparisons)

    def check(self, value, maximum):
        if value > maximum:
            raise WorkbookParseError("TECHNICAL_CAPACITY_EXCEEDED")

    def value(self, value, *, shared=False):
        size = len((value or "").encode("utf-8"))
        self.check(size, self.limits.text_value_bytes)
        self.text += size
        self.check(self.text, self.limits.text_bytes)
        if shared:
            self.shared += size
            self.check(self.shared, self.limits.shared_text_bytes)
        return value

    def append(self, target, value, cap=None):
        if cap is not None:
            self.check(len(target) + 1, cap)
        # Count every appearance, including reused shared strings and section evidence.
        self.evidence += self.size(value)
        self.check(self.evidence, self.limits.evidence_bytes)
        target.append(value)

    def size(self, value):
        if isinstance(value, str):
            return len(value.encode("utf-8"))
        if is_dataclass(value):
            return sum(self.size(getattr(value, f.name)) for f in fields(value))
        if isinstance(value, (tuple, list)):
            return sum(self.size(v) for v in value)
        return 0


def decimal_value(raw):
    if raw is None:
        return ValueStatus.INVALID, None
    try:
        # String construction ignores precision but platform exponent limits can
        # signal InvalidOperation. Isolate traps/flags from the caller context.
        with localcontext() as context:
            context.traps[InvalidOperation] = True
            value = Decimal(raw)
    except DecimalException:
        return ValueStatus.INVALID, None
    if not value.is_finite():
        return ValueStatus.NONFINITE, None
    if not NUMBER.fullmatch(raw):
        return ValueStatus.INVALID, None
    return ValueStatus.NUMERIC, value


def text_money(text):
    """Only explicit Rp grouping or plain integers; punctuation alone is ambiguous."""
    cleaned = (text or "").strip()
    if not cleaned:
        return ValueStatus.MISSING, None
    if re.fullmatch(r"[+-]?[0-9]+", cleaned):
        return decimal_value(cleaned)
    if re.fullmatch(
        r"Rp\s*[+-]?(?:[0-9]{1,3}(?:\.[0-9]{3})+|[0-9]+)(?:,[0-9]{1,2})?", cleaned, re.I
    ):
        return decimal_value(
            re.sub(r"^Rp\s*", "", cleaned, flags=re.I)
            .replace(".", "")
            .replace(",", ".")
        )
    return ValueStatus.AMBIGUOUS, None


def column_name(column):
    result = ""
    while column:
        column, rem = divmod(column - 1, 26)
        result = chr(65 + rem) + result
    return result


# --- the whole workbook, cell by cell ---------------------------------------------

# Built-in number formats (ECMA-376 §18.8.30) by the kind of figure they show.
_PERCENT_FORMATS = frozenset({9, 10})
_DATE_FORMATS = frozenset({*range(14, 23), 45, 46, 47})
_CURRENCY_FORMATS = frozenset({5, 6, 7, 8, 42, 44})
_CURRENCY_MARKS = ("[$", "rp", "idr", "$", "€", "£", "¥")
_QUOTED = re.compile(r'"[^"]*"|\\.|\[[^\]]*\]')
# A locale tag without a currency symbol, such as [$-421] before a date.
_LOCALE_ONLY = re.compile(r"\[\$-[^\]]*\]")
_DATE_TOKENS = re.compile(r"[ymdhs]", re.I)
SHOWN_DIGITS = 15


def number_format_kind(ident: int, code: str | None) -> str:
    """`currency`, `percent`, `date` or `plain`, from a cell's number format."""
    if code is None:
        if ident in _PERCENT_FORMATS:
            return "percent"
        if ident in _DATE_FORMATS:
            return "date"
        return "currency" if ident in _CURRENCY_FORMATS else "plain"
    bare = _QUOTED.sub("", code)
    if "%" in bare:
        return "percent"
    if any(mark in _LOCALE_ONLY.sub("", code).casefold() for mark in _CURRENCY_MARKS):
        return "currency"
    if bare.casefold() != "general" and _DATE_TOKENS.search(bare):
        return "date"
    return "plain"


def shown_number(value: Decimal) -> Decimal:
    """A cell's number as Excel shows it: at most 15 significant digits, so
    the binary leftovers of a stored double (87.114000000000004) drop off."""
    if value.is_zero():
        return Decimal(0)
    step = Decimal(1).scaleb(value.adjusted() - SHOWN_DIGITS + 1)
    if value.as_tuple().exponent >= step.as_tuple().exponent:  # pyright: ignore[reportOperatorIssue]
        return value
    try:
        with localcontext() as context:
            context.traps[InvalidOperation] = True
            return value.quantize(step, rounding=ROUND_HALF_UP)
    except DecimalException:
        return value


@dataclass(frozen=True, slots=True)
class WorkbookCell:
    """One cell that holds something: a value, or at least a formula."""

    coordinate: str
    row: int
    column: int
    status: ValueStatus
    # The text of a text cell or of a formula's cached text; the lexeme of a number.
    text: str | None
    # NUMERIC cells only, as Excel shows it (`shown_number`).
    number: Decimal | None
    formula: str | None
    # `currency`, `percent`, `date` or `plain`.
    number_format: str


@dataclass(frozen=True, slots=True)
class WorkbookSheet:
    name: str
    # The sheet is hidden in the workbook.
    hidden: bool
    # Row by row, left to right. Empty cells, also formatted ones, are left out.
    cells: tuple[WorkbookCell, ...]
    merged_ranges: tuple[str, ...]
    # Hidden rows and hidden columns, of those that hold something.
    hidden_rows: frozenset[int]
    hidden_columns: frozenset[int]


def _holds_something(evidence) -> bool:
    if evidence.formula is not None:
        return True
    if evidence.status == ValueStatus.MISSING:
        return False
    return not (
        evidence.status == ValueStatus.TEXT and not (evidence.text or "").strip()
    )


class DeterministicWorkbookParser:
    parser_version = PARSER_VERSION

    def __init__(self, limits=None):
        self.limits = limits or ParserLimits()

    def parse(self, document_id, xlsx_bytes):
        if not isinstance(document_id, str) or not document_id:
            raise WorkbookParseError("INVALID_DOCUMENT_ID")
        budget = Budget(self.limits)
        budget.value(document_id)
        try:
            validate_content(xlsx_bytes, "xlsx", self.limits.structural)
        except DocumentError as exc:
            code = (
                "TECHNICAL_CAPACITY_EXCEEDED"
                if exc.code == "DOCUMENT_LIMIT_EXCEEDED"
                else "DOCUMENT_UNREADABLE"
            )
            raise WorkbookParseError(code) from exc
        return self._read(
            xlsx_bytes, lambda archive: self._parse(document_id, archive, budget)
        )

    def workbook(self, xlsx_bytes) -> tuple[WorkbookSheet, ...]:
        """Every worksheet with its cells that hold something, in workbook order.

        The structural validator runs first; its DocumentError (empty, not a
        workbook, macro, over a limit) reaches the caller unchanged. A part
        that cannot be read after that raises WorkbookParseError. Chart sheets
        have no cells and are left out.
        """
        validate_content(xlsx_bytes, "xlsx", self.limits.structural)
        budget = Budget(self.limits)
        return self._read(xlsx_bytes, lambda archive: self._workbook(archive, budget))

    def _read(self, xlsx_bytes, read):
        try:
            with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as archive:
                return read(archive)
        except WorkbookParseError:
            raise
        except DocumentError as exc:
            code = (
                "TECHNICAL_CAPACITY_EXCEEDED"
                if exc.code == "DOCUMENT_LIMIT_EXCEEDED"
                else "DOCUMENT_UNREADABLE"
            )
            raise WorkbookParseError(code) from exc
        except (ValueError, KeyError, IndexError, zipfile.BadZipFile) as exc:
            raise WorkbookParseError("DOCUMENT_UNREADABLE") from exc

    def _xml(self, archive, part):
        # Structural preflight has checked the parts this reader opens (depth, nodes,
        # expanded bytes); a part it does not read is never checked or expanded.
        return ElementTree.fromstring(
            archive.read(part),
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        )

    def _text(self, element, budget, *, shared=False):
        chunks = []
        size = 0
        for node in element.iter(NS + "t"):
            text = node.text or ""
            size += len(text.encode("utf-8"))
            budget.check(size, self.limits.text_value_bytes)
            chunks.append(text)
        budget.check(budget.text + size, self.limits.text_bytes)
        if shared:
            budget.check(budget.shared + size, self.limits.shared_text_bytes)
        return budget.value("".join(chunks), shared=shared)

    def _shared_strings(self, archive, budget):
        shared = []
        if "xl/sharedStrings.xml" in archive.namelist():
            for entry in self._xml(archive, "xl/sharedStrings.xml"):
                if entry.tag != NS + "si":
                    raise WorkbookParseError("DOCUMENT_UNREADABLE")
                budget.check(len(shared) + 1, self.limits.shared_strings)
                shared.append(self._text(entry, budget, shared=True))
        return shared

    def _targets(self, archive, kind):
        rels = self._xml(archive, "xl/_rels/workbook.xml.rels")
        return {
            r.get("Id"): _internal_target("xl/workbook.xml", r.get("Target"))
            for r in rels
            if r.get("TargetMode") != "External"
            and r.get("Type") == f"{DOC_REL_NS}/{kind}"
        }

    def _merges(self, root, budget):
        merges, merge_names = [], []
        for merge in root.findall(NS + "mergeCells/" + NS + "mergeCell"):
            budget.merges += 1
            budget.check(budget.merges, self.limits.merged_ranges)
            ref = merge.get("ref", "")
            endpoints = ref.split(":")
            if len(endpoints) != 2:
                raise WorkbookParseError("DOCUMENT_UNREADABLE")
            start, end = (_coordinate(v, self.limits.structural) for v in endpoints)
            if start[0] > end[0] or start[1] > end[1]:
                raise WorkbookParseError("DOCUMENT_UNREADABLE")
            merges.append((*start, *end))
            merge_names.append(ref)
        return merges, merge_names

    def _parse(self, doc, archive, budget):
        shared = self._shared_strings(archive, budget)
        destinations = self._targets(archive, "worksheet")
        workbook = self._xml(archive, "xl/workbook.xml")
        sheets, groups, components, notices = [], [], [], []
        seen_sheets = set()
        for sheet in workbook.find(NS + "sheets"):
            sheet_id = sheet.get("sheetId", "")
            name = budget.value(sheet.get("name", ""))
            if not sheet_id or sheet_id in seen_sheets or not name:
                raise WorkbookParseError("DOCUMENT_UNREADABLE")
            seen_sheets.add(sheet_id)
            root = self._xml(archive, destinations[sheet.get(f"{{{DOC_REL_NS}}}id")])
            cells, rows = {}, {}
            for row in root.findall(NS + "sheetData/" + NS + "row"):
                for cell in row.findall(NS + "c"):
                    coordinate = cell.get("r")
                    r, c = _coordinate(coordinate, self.limits.structural)
                    if r != int(row.get("r")) or (r, c) in cells:
                        raise WorkbookParseError("DOCUMENT_UNREADABLE")
                    evidence = self._cell(doc, sheet_id, name, cell, shared, budget)
                    budget.evidence += budget.size(evidence)
                    budget.check(budget.evidence, self.limits.evidence_bytes)
                    cells[r, c] = evidence
                    rows.setdefault(r, {})[c] = evidence
            merges, merge_names = self._merges(root, budget)
            try:
                layout = self._headers(
                    doc,
                    sheet_id,
                    cells,
                    merges,
                    self.limits.groups - len(groups),
                    budget,
                )
            except UnsupportedLayout:
                layout = None
            if layout is None:
                status = (
                    "RECAP"
                    if any(
                        norm(v.text) in ("jumlah harga", "amount", "total price")
                        for (r, c), v in cells.items()
                        if r <= self.limits.header_search_rows
                    )
                    and not any(
                        norm(v.text) in ("harga satuan", "unit price", "unitprice")
                        for (r, c), v in cells.items()
                        if r <= self.limits.header_search_rows
                    )
                    else "UNSUPPORTED_LAYOUT"
                )
                budget.append(notices, RowNotice(sheet_id, 0, status, ()))
            else:
                status = "SUPPORTED"
                end_header, desc_span, code_col, qty_col, unit_col, sheet_groups = (
                    layout
                )
                for group in sheet_groups:
                    budget.append(groups, group, self.limits.groups)
                sections = []
                section_codes = []
                for row_number, row in sorted(rows.items()):
                    if row_number <= end_header:
                        continue
                    # Within the discovered description span, nested rows may move code
                    # and description rightward. Never inherit merged body values.
                    desc_values = [
                        v
                        for c, v in sorted(row.items())
                        if desc_span[0] <= c <= desc_span[1]
                        and v.text
                        and norm(v.text) not in ("-", "")
                    ]
                    description = next(
                        (
                            v
                            for v in reversed(desc_values)
                            if not CODE.fullmatch(v.text.strip())
                        ),
                        None,
                    )
                    code = row.get(code_col)
                    if code is None or not (code.text or code.raw_lexeme):
                        code = next(
                            (
                                v
                                for v in desc_values
                                if CODE.fullmatch((v.text or "").strip())
                            ),
                            None,
                        )
                    quantity, unit = row.get(qty_col), row.get(unit_col)
                    if description is None:
                        if (
                            quantity is not None
                            and unit is not None
                            and (unit.text or unit.raw_lexeme)
                        ):
                            budget.append(
                                notices,
                                RowNotice(
                                    sheet_id,
                                    row_number,
                                    "UNCLEAR",
                                    tuple(v for v in (code, quantity, unit) if v),
                                ),
                            )
                        continue
                    label = norm(description.text)
                    if any(
                        label.startswith(x)
                        for x in (
                            "total",
                            "sub total",
                            "subtotal",
                            "jumlah harga",
                            "pembulatan",
                            "keuntungan",
                            "terbilang",
                        )
                    ):
                        role = "SUBTOTAL"
                    elif (
                        quantity is not None
                        and quantity.status != ValueStatus.MISSING
                        and unit is not None
                        and (unit.text or unit.raw_lexeme)
                    ):
                        role = "ITEM"
                    elif code is not None and re.fullmatch(
                        r"[IVXLCDM]+", (code.text or code.raw_lexeme or "").strip()
                    ):
                        role = "SECTION"
                    elif (
                        code is not None
                        and CODE.fullmatch((code.text or "").strip())
                        and quantity is not None
                        and quantity.status == ValueStatus.MISSING
                        and (unit is None or not unit.text)
                        and all(
                            (
                                row.get(col.column) is None
                                or row[col.column].status == ValueStatus.MISSING
                            )
                            for group in sheet_groups
                            for col in group.columns
                        )
                    ):
                        role = "SECTION"
                    elif norm((row.get(code_col) or description).text) == "-" or any(
                        v.text == "-" for v in row.values()
                    ):
                        role = "SUPPORT"
                    elif code is None or not (code.text or code.raw_lexeme):
                        role = (
                            "TITLE"
                            if (
                                quantity is None
                                or quantity.status == ValueStatus.MISSING
                            )
                            and (unit is None or not unit.text)
                            else "UNCLEAR"
                        )
                    else:
                        role = "UNCLEAR"
                    if role == "SECTION":
                        section_code = code.text or code.raw_lexeme or ""
                        if re.fullmatch(r"[IVXLCDM]+", section_code):
                            sections, section_codes = [description], [section_code]
                        else:
                            while (
                                section_codes
                                and CODE.fullmatch(section_codes[-1])
                                and not section_code.startswith(section_codes[-1] + ".")
                            ):
                                section_codes.pop()
                                sections.pop()
                            section_codes.append(section_code)
                            sections.append(description)
                    if role != "ITEM":
                        budget.append(
                            notices,
                            RowNotice(
                                sheet_id,
                                row_number,
                                role,
                                tuple(
                                    v for v in (code, description, quantity, unit) if v
                                ),
                            ),
                        )
                        continue
                    for group in sheet_groups:
                        for column in group.columns:
                            price = row.get(column.column) or self._missing(
                                doc, sheet_id, name, row_number, column.column
                            )
                            if price.status == ValueStatus.TEXT:
                                status_value, numeric = text_money(price.text)
                                price = CellEvidence(
                                    doc,
                                    sheet_id,
                                    name,
                                    price.coordinate,
                                    price.xml_type,
                                    price.raw_lexeme,
                                    price.text,
                                    price.formula,
                                    status_value,
                                    numeric,
                                )
                            item_id = identity(doc, sheet_id, row_number)
                            candidate = ItemComponentCandidate(
                                identity(
                                    doc,
                                    sheet_id,
                                    row_number,
                                    column.category,
                                    group.group_id,
                                ),
                                item_id,
                                doc,
                                sheet_id,
                                row_number,
                                group.group_id,
                                column.category,
                                code,
                                description,
                                quantity,
                                unit,
                                tuple(sections),
                                price,
                            )
                            budget.append(components, candidate, self.limits.components)
            budget.append(
                sheets,
                SheetCandidates(
                    sheet_id, name, tuple(cells.values()), tuple(merge_names), status
                ),
            )
        return WorkbookCandidates(
            doc, tuple(sheets), tuple(groups), tuple(components), tuple(notices)
        )

    def _missing(self, doc, sheet_id, name, row, column):
        return CellEvidence(
            doc,
            sheet_id,
            name,
            f"{column_name(column)}{row}",
            "n",
            None,
            None,
            None,
            ValueStatus.MISSING,
            None,
        )

    def _cell(self, doc, sheet_id, name, cell, shared, budget):
        kind = cell.get("t", "n")
        value = cell.find(NS + "v")
        formula_element = cell.find(NS + "f")
        formula = (
            budget.value(formula_element.text or "")
            if formula_element is not None
            else None
        )
        raw = budget.value(value.text) if value is not None else None
        text = None
        numeric = None
        if formula_element is not None:
            if value is None:
                status = ValueStatus.MISSING_CACHE
            elif not raw:
                status = ValueStatus.EMPTY_CACHE
            elif kind in ("str", "s", "inlineStr"):
                status = ValueStatus.TEXT_CACHE
                if kind == "s":
                    if not raw.isascii() or not raw.isdigit() or len(raw) > 6:
                        raise WorkbookParseError("DOCUMENT_UNREADABLE")
                    text = shared[int(raw)]
                elif kind == "str":
                    text = raw
            elif kind == "e":
                status = ValueStatus.ERROR
            elif kind == "b":
                status = ValueStatus.BOOLEAN
            elif kind in ("n", ""):
                status, numeric = decimal_value(raw)
            else:
                status = ValueStatus.INVALID
        elif kind == "s":
            if raw is None or not raw.isascii() or not raw.isdigit() or len(raw) > 6:
                raise WorkbookParseError("DOCUMENT_UNREADABLE")
            text = shared[int(raw)]
            status = ValueStatus.TEXT
        elif kind == "inlineStr":
            inline = cell.find(NS + "is")
            text = self._text(inline, budget) if inline is not None else ""
            status = ValueStatus.TEXT
        elif kind == "str":
            text, status = raw, ValueStatus.TEXT
        elif kind == "e":
            status = ValueStatus.ERROR
        elif kind == "b":
            status = ValueStatus.BOOLEAN
        elif kind not in ("n", ""):
            status = ValueStatus.INVALID
        elif raw is None or raw == "":
            status = ValueStatus.MISSING
        else:
            status, numeric = decimal_value(raw)
        # Numeric codes/descriptions may still be represented by their exact lexeme.
        if (
            text is None
            and formula_element is None
            and raw is not None
            and status == ValueStatus.NUMERIC
        ):
            text = raw
        return CellEvidence(
            doc,
            sheet_id,
            name,
            cell.get("r"),
            kind,
            raw,
            text,
            formula,
            status,
            numeric,
            "UNVERIFIED" if formula_element is not None else None,
        )

    def _headers(self, doc, sheet_id, cells, merges, remaining_groups, budget):
        def inherited(row, col):
            direct = cells.get((row, col))
            result = direct if direct is not None and direct.text else None
            for r1, c1, r2, c2 in merges:
                budget.header_compare()
                if r1 <= row <= r2 and c1 <= col <= c2:
                    candidate = cells.get((r1, c1))
                    if candidate is not None and candidate.text:
                        if (
                            result is not None
                            and result.coordinate != candidate.coordinate
                        ):
                            raise UnsupportedLayout()
                        result = candidate
            return result

        def span(evidence):
            r, c = _coordinate(evidence.coordinate, self.limits.structural)
            result = None
            for r1, c1, _r2, c2 in merges:
                budget.header_compare()
                if (r1, c1) == (r, c):
                    if result is not None and result != (c1, c2):
                        raise UnsupportedLayout()
                    result = c1, c2
            return result or (c, c)

        price_cells = [
            (r, c, v)
            for (r, c), v in cells.items()
            if r <= self.limits.header_search_rows
            and norm(v.text) in ("harga satuan", "unit price", "unitprice")
        ]
        if not price_cells:
            return None
        groups_by_key = {}
        end_header = 0
        for r, c, value in price_cells:
            left, right = span(value)
            parent = None
            for above in range(r - 1, max(0, r - self.limits.header_depth), -1):
                candidate = inherited(above, c)
                if candidate and any(
                    x in norm(candidate.text)
                    for x in (
                        "owner estimate",
                        "penawaran",
                        "quotation",
                        "offer",
                        "price set",
                    )
                ):
                    span(candidate)
                    parent = candidate
                    break
            key = parent.coordinate if parent else value.coordinate
            label = parent.text if parent else "UNIT_PRICE_SET"
            if key not in groups_by_key and len(groups_by_key) + 1 > remaining_groups:
                raise WorkbookParseError("TECHNICAL_CAPACITY_EXCEEDED")
            columns = []
            for col in range(left, right + 1):
                for below in range(
                    r,
                    min(
                        self.limits.header_search_rows, r + self.limits.header_depth - 1
                    )
                    + 1,
                ):
                    category_evidence = inherited(below, col)
                    word = norm(category_evidence.text) if category_evidence else ""
                    category = (
                        Category.MATERIAL
                        if word == "material"
                        else Category.SERVICE
                        if word in ("jasa", "service", "labor")
                        else None
                    )
                    if category:
                        budget.evidence += budget.size(
                            tuple(v for v in (parent, value, category_evidence) if v)
                        )
                        budget.check(budget.evidence, self.limits.evidence_bytes)
                        columns.append(
                            PriceColumn(
                                category,
                                col,
                                tuple(
                                    v for v in (parent, value, category_evidence) if v
                                ),
                            )
                        )
                        end_header = max(end_header, below)
                        break
            if columns:
                existing = groups_by_key.get(key, (label, []))
                if len(existing[1]) + len(columns) > self.limits.structural.columns:
                    raise WorkbookParseError("TECHNICAL_CAPACITY_EXCEEDED")
                if len({col.column for col in existing[1] + columns}) != len(
                    existing[1]
                ) + len(columns):
                    return None
                existing[1].extend(columns)
                if key not in groups_by_key:
                    if len(groups_by_key) + 1 > remaining_groups:
                        raise WorkbookParseError("TECHNICAL_CAPACITY_EXCEEDED")
                groups_by_key[key] = existing
        if not groups_by_key:
            return None

        def unique_header(words, *, strip_dot=False):
            matches = []
            for (row, column), evidence in cells.items():
                word = norm(evidence.text)
                if strip_dot:
                    word = word.rstrip(".")
                if row <= end_header and word in words:
                    matches.append((column, evidence))
            if len(matches) > 1:
                raise UnsupportedLayout()
            return matches[0] if matches else (None, None)

        _, description = unique_header(
            ("uraian pekerjaan", "description", "item description")
        )
        code, _ = unique_header(("no", "kode", "code", "item code"), strip_dot=True)
        _, volume = unique_header(("volume", "quantity", "qty"))
        unit, _ = unique_header(("unit", "satuan"))
        if description is None or code is None or volume is None:
            return None
        qty_start, qty_end = span(volume)
        # A two-column VOLUME header explicitly describes quantity + unit in these
        # supported BOQ layouts. A larger/unknown span is not guessed.
        if unit is None and qty_end - qty_start == 1:
            unit = qty_end
        if unit is None:
            return None
        groups = tuple(
            PriceGroup(identity(doc, sheet_id, key), sheet_id, label, tuple(columns))
            for key, (label, columns) in groups_by_key.items()
        )
        return end_header, span(description), code, qty_start, unit, groups

    def _number_formats(self, archive, targets):
        part = next(iter(targets.values()), None)
        if part is None or part not in archive.namelist():
            return ()
        root = self._xml(archive, part)

        def ident(element):
            value = element.get("numFmtId", "0")
            return (
                int(value)
                if value.isascii() and value.isdigit() and len(value) <= 6
                else 0
            )

        custom = {
            ident(item): item.get("formatCode", "")
            for item in root.findall(NS + "numFmts/" + NS + "numFmt")
        }
        return tuple(
            number_format_kind(ident(xf), custom.get(ident(xf)))
            for xf in root.findall(NS + "cellXfs/" + NS + "xf")
        )

    def _workbook(self, archive, budget):
        shared = self._shared_strings(archive, budget)
        worksheets = self._targets(archive, "worksheet")
        formats = self._number_formats(archive, self._targets(archive, "styles"))
        columns = self.limits.structural.columns
        sheets = []
        for sheet in self._xml(archive, "xl/workbook.xml").find(NS + "sheets"):
            name = budget.value(sheet.get("name", ""))
            part = worksheets.get(sheet.get(f"{{{DOC_REL_NS}}}id"))
            if part is None:  # a chart sheet: nothing to read
                continue
            root = self._xml(archive, part)
            hidden_columns = set()
            for col in root.findall(NS + "cols/" + NS + "col"):
                if col.get("hidden") in ("1", "true"):
                    low, high = int(col.get("min", "0")), int(col.get("max", "0"))
                    hidden_columns.update(range(max(low, 1), min(high, columns) + 1))
            cells, seen, hidden_rows = [], set(), set()
            for row in root.findall(NS + "sheetData/" + NS + "row"):
                number = int(row.get("r", ""))
                found = False
                for cell in row.findall(NS + "c"):
                    r, c = _coordinate(cell.get("r", ""), self.limits.structural)
                    if r != number or (r, c) in seen:
                        raise WorkbookParseError("DOCUMENT_UNREADABLE")
                    seen.add((r, c))
                    evidence = self._cell("", "", name, cell, shared, budget)
                    if not _holds_something(evidence):
                        continue
                    budget.evidence += budget.size(evidence)
                    budget.check(budget.evidence, self.limits.evidence_bytes)
                    style = cell.get("s", "0")
                    index = int(style) if style.isascii() and style.isdigit() else 0
                    cells.append(
                        WorkbookCell(
                            evidence.coordinate,
                            r,
                            c,
                            evidence.status,
                            evidence.text,
                            shown_number(evidence.numeric_value)
                            if evidence.numeric_value is not None
                            else None,
                            evidence.formula,
                            formats[index] if index < len(formats) else "plain",
                        )
                    )
                    found = True
                if found and row.get("hidden") in ("1", "true"):
                    hidden_rows.add(number)
            _, merged = self._merges(root, budget)
            sheets.append(
                WorkbookSheet(
                    name,
                    sheet.get("state") in ("hidden", "veryHidden"),
                    tuple(cells),
                    tuple(merged),
                    frozenset(hidden_rows),
                    # Only those that hold something.
                    frozenset(hidden_columns & {cell.column for cell in cells}),
                )
            )
        return tuple(sheets)
