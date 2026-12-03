"""Bounded structural validation only. Never calculate, extract, or fetch links.

A spreadsheet is .xlsx, .xlsm or .xls; which format it is comes from its first
bytes, not its name: a ZIP is OOXML, an OLE compound file is Excel 97-2003
(BIFF, read with xlrd). Macros, chart sheets and formatted empty cells are
kept and never read: macro parts and sheets are not opened, no formula is
evaluated, no link is followed. What bounds a file is its size, its expanded
size and XML nodes, and the number of cells that hold something.

Only the parts PRISM reads are opened and count toward the expanded size: the
package and workbook relationships, the content types, the workbook, its
worksheets, styles and shared strings. Every other part (external-link
caches, pictures, macros, chart sheets) is kept as it is and never opened, so
a workbook made large by its link caches is not refused for them.
"""

import io
import posixpath
import re
import stat
import unicodedata
import zipfile
from dataclasses import dataclass
from urllib.parse import unquote_to_bytes
from xml.etree.ElementTree import Element

import xlrd
from defusedxml import ElementTree
from pypdf import PdfReader

from ..contracts import DocumentError

PDF_MIME = "application/pdf"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
XLSM_MIME = "application/vnd.ms-excel.sheet.macroEnabled.12"
XLS_MIME = "application/vnd.ms-excel"
# An OE or a Rincian Penawaran, by extension.
SPREADSHEET_TYPES = {"xlsx": XLSX_MIME, "xlsm": XLSM_MIME, "xls": XLS_MIME}
ZIP_SIGNATURE = b"PK\x03\x04"
OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
DOC_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
WORKBOOK_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
)
# A workbook, with or without macros, or a template of one.
WORKBOOK_TYPES = frozenset(
    {
        WORKBOOK_TYPE,
        "application/vnd.ms-excel.sheet.macroEnabled.main+xml",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.template.main+xml",
        "application/vnd.ms-excel.template.macroEnabled.main+xml",
    }
)
WORKSHEET_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
)
CELL = re.compile(r"([A-Z]{1,3})([1-9][0-9]*)\Z")
# Children of a cell that hold something; a cell with none is formatting only.
FILLED = frozenset({f"{{{SHEET_NS}}}v", f"{{{SHEET_NS}}}f", f"{{{SHEET_NS}}}is"})
# Excel's grid. A sheet formatted to its last row or column is still a sheet.
EXCEL_ROWS = 1_048_576
EXCEL_COLUMNS = 16_384


@dataclass(frozen=True)
class ValidationLimits:
    # About twice the entries of a 50 MiB workbook made of external-link
    # caches, the largest kind of OE seen; counted before the archive opens.
    zip_entries: int = 40_000
    expanded_bytes: int = 50 * 1024 * 1024
    entry_bytes: int = 10 * 1024 * 1024
    worksheets: int = 32
    rows: int = EXCEL_ROWS
    columns: int = EXCEL_COLUMNS
    # Cells that hold something; formatted empty cells are not counted.
    cells: int = 500_000
    pdf_pages: int = 500
    xml_nodes: int = 1_000_000
    xml_depth: int = 128


class StructuralContentValidator:
    def __init__(self, limits: ValidationLimits | None = None):
        self.limits = limits or ValidationLimits()

    def describe(self, filename: str, content_type: str) -> tuple[str, str]:
        return file_kind(filename, content_type)

    def validate(self, content: bytes, extension: str) -> None:
        validate_content(content, extension, self.limits)


def decode_filename(value: str) -> str:
    """The filename header is percent-encoded UTF-8, never a path."""
    try:
        if len(value.encode("ascii")) > 2048 or re.search(
            r"%(?![0-9A-Fa-f]{2})", value
        ):
            raise ValueError
        name = unquote_to_bytes(value).decode("utf-8", errors="strict")
        if not name.strip() or len(name) > 255:
            raise ValueError
        if any(unicodedata.category(c) == "Cc" for c in name):
            raise ValueError
    except (ValueError, UnicodeError) as exc:
        raise DocumentError("INVALID_DOCUMENT_FILENAME") from exc
    return name


def file_kind(filename: str, declared_type: str) -> tuple[str, str]:
    extension = filename.rsplit(".", 1)[-1].lower()
    types = {"pdf": PDF_MIME, "xlsx": XLSX_MIME}
    if extension not in types or declared_type != types[extension]:
        raise DocumentError("UNSUPPORTED_DOCUMENT", 415)
    return extension, types[extension]


def spreadsheet_kind(filename: str) -> tuple[str, str]:
    """The extension and content type of an OE or Rincian Penawaran file."""
    extension = filename.rsplit(".", 1)[-1].lower()
    if extension not in SPREADSHEET_TYPES:
        raise DocumentError("UNSUPPORTED_DOCUMENT", 415)
    return extension, SPREADSHEET_TYPES[extension]


def kept_extension(content: bytes, extension: str) -> str:
    """The extension a validated spreadsheet is kept under: `xls` for an OLE
    file, else the named `xlsx` or `xlsm` (a ZIP named .xls is an `xlsx`)."""
    if content.startswith(OLE_SIGNATURE):
        return "xls"
    return extension if extension in ("xlsx", "xlsm") else "xlsx"


def _reject(code: str = "DOCUMENT_UNREADABLE") -> None:
    raise DocumentError(code)


def validate_content(content: bytes, extension: str, limits: ValidationLimits) -> None:
    if not content:
        _reject("EMPTY_DOCUMENT")
    try:
        if extension == "pdf":
            if not content.startswith(b"%PDF-"):
                raise DocumentError("DOCUMENT_TYPE_MISMATCH", 415)
            reader = PdfReader(io.BytesIO(content), strict=True)
            try:
                if reader.is_encrypted:
                    _reject("ENCRYPTED_DOCUMENT")
                if reader.root_object.get("/Type") != "/Catalog":
                    _reject()
                declared_count = reader.root_object["/Pages"].get("/Count")
                if type(declared_count) is not int and not isinstance(
                    declared_count, int
                ):
                    _reject()
                if not 1 <= declared_count <= limits.pdf_pages:
                    _reject("DOCUMENT_LIMIT_EXCEEDED")
                count = len(reader.pages)
                if not count:
                    _reject()
                if count > limits.pdf_pages:
                    _reject("DOCUMENT_LIMIT_EXCEEDED")
            finally:
                reader.close()
        elif content.startswith(ZIP_SIGNATURE):
            _validate_xlsx(content, limits)
        elif content.startswith(OLE_SIGNATURE):
            open_xls(content, limits)
        else:
            raise DocumentError("DOCUMENT_TYPE_MISMATCH", 415)
    except DocumentError:
        raise
    except Exception as exc:
        # Parser diagnostics often contain source bytes, paths or XML values.
        raise DocumentError("DOCUMENT_UNREADABLE") from exc


def _coordinate(value: str, limits: ValidationLimits) -> tuple[int, int]:
    match = CELL.fullmatch(value)
    if match is None:
        _reject()
    assert match is not None
    column = 0
    for char in match[1]:
        column = column * 26 + ord(char) - ord("A") + 1
    # Bound digit length before integer conversion; Excel's last row has 7.
    if len(match[2]) > 7:
        _reject("DOCUMENT_LIMIT_EXCEEDED")
    row = int(match[2])
    if column > limits.columns or row > limits.rows:
        _reject("DOCUMENT_LIMIT_EXCEEDED")
    return row, column


def _xml(
    data: bytes, limits: ValidationLimits, *, worksheet=False
) -> tuple[Element, int]:
    nodes = depth = cells = 0
    root = None
    for event, element in ElementTree.iterparse(
        io.BytesIO(data),
        events=("start", "end"),
        forbid_dtd=True,
        forbid_entities=True,
        forbid_external=True,
    ):
        if event == "start":
            depth += 1
            nodes += 1
            if root is None:
                root = element
                worksheet = worksheet or root.tag == f"{{{SHEET_NS}}}worksheet"
            if depth > limits.xml_depth or nodes > limits.xml_nodes:
                _reject("DOCUMENT_LIMIT_EXCEEDED")
            if worksheet:
                if element.tag == f"{{{SHEET_NS}}}dimension":
                    for value in element.get("ref", "").split(":"):
                        _coordinate(value, limits)
                elif element.tag == f"{{{SHEET_NS}}}row":
                    value = element.get("r", "")
                    if not value.isascii() or not value.isdigit() or len(value) > 7:
                        _reject()
                    if not 1 <= int(value) <= limits.rows:
                        _reject("DOCUMENT_LIMIT_EXCEEDED")
                elif element.tag == f"{{{SHEET_NS}}}c":
                    _coordinate(element.get("r", ""), limits)
        else:
            depth -= 1
            if worksheet:
                if element.tag == f"{{{SHEET_NS}}}c" and any(
                    child.tag in FILLED for child in element
                ):
                    cells += 1
                    if cells > limits.cells:
                        _reject("DOCUMENT_LIMIT_EXCEEDED")
                element.clear()
    if root is None:
        _reject()
    assert root is not None
    return root, cells


def _internal_target(source: str, target: str) -> str:
    if "\\" in target or "#" in target or "?" in target or ":" in target:
        _reject()
    path = posixpath.normpath(posixpath.join(posixpath.dirname(source), target))
    if path.startswith("/"):
        path = path[1:]
    if path == ".." or path.startswith("../"):
        _reject()
    return path


def _relationships(
    root: Element, source: str, parts: set[str]
) -> dict[str, tuple[str, str]]:
    if root.tag != f"{{{REL_NS}}}Relationships":
        _reject()
    result = {}
    seen = set()
    for rel in root:
        ident, kind, target = (rel.get(key, "") for key in ("Id", "Type", "Target"))
        if rel.tag != f"{{{REL_NS}}}Relationship" or not all((ident, kind, target)):
            _reject()
        if ident in seen or len(target) > 8192:
            _reject()
        seen.add(ident)
        mode = rel.get("TargetMode", "Internal")
        if mode == "External":
            # Preserve inert metadata; never resolve, trust, or fetch this target.
            continue
        if mode != "Internal":
            _reject()
        destination = _internal_target(source, target)
        if destination not in parts:
            _reject()
        result[ident] = (kind, destination)
    return result


CENTRAL_ENTRY = b"PK\x01\x02"
# Parts besides the worksheets that the readers open through the workbook's
# relationships, by relationship type.
READ_RELATIONS = frozenset((f"{DOC_REL_NS}/styles", f"{DOC_REL_NS}/sharedStrings"))


class _Parts:
    """Opens the parts PRISM reads, each once, within the limits: a part's
    declared size is checked before it is opened, and only opened parts count
    toward the expanded size and the cells."""

    def __init__(self, archive: zipfile.ZipFile, limits: ValidationLimits):
        self.archive = archive
        self.limits = limits
        self.expanded = self.cells = 0
        self.roots: dict[str, Element] = {}

    def read(self, name: str, *, worksheet: bool = False) -> Element:
        if name in self.roots:
            return self.roots[name]
        entry = self.archive.getinfo(name)
        if entry.is_dir():
            _reject()
        limits = self.limits
        if (
            entry.file_size > limits.entry_bytes
            or self.expanded + entry.file_size > limits.expanded_bytes
        ):
            _reject("DOCUMENT_LIMIT_EXCEEDED")
        with self.archive.open(entry) as stream:
            data = stream.read(limits.entry_bytes + 1)
        self.expanded += len(data)
        if len(data) > limits.entry_bytes or self.expanded > limits.expanded_bytes:
            _reject("DOCUMENT_LIMIT_EXCEEDED")
        root, count = _xml(data, limits, worksheet=worksheet)
        self.cells += count
        if self.cells > limits.cells:
            _reject("DOCUMENT_LIMIT_EXCEEDED")
        self.roots[name] = root
        return root


def _validate_xlsx(content: bytes, limits: ValidationLimits) -> None:
    # Every central directory entry starts with this signature, so its count
    # bounds the entries before the archive's directory is held in memory.
    if content.count(CENTRAL_ENTRY) > limits.zip_entries:
        _reject("DOCUMENT_LIMIT_EXCEEDED")
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        entries = archive.infolist()
        if len(entries) > limits.zip_entries:
            _reject("DOCUMENT_LIMIT_EXCEEDED")
        names = set()
        for entry in entries:
            name = entry.filename
            if entry.flag_bits & 1:
                _reject("ENCRYPTED_DOCUMENT")
            if (
                name in names
                or "\\" in name
                or name.startswith("/")
                or any(p in (".", "..", "") for p in name.rstrip("/").split("/"))
                or stat.S_ISLNK(entry.external_attr >> 16)
                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            ):
                _reject()
            names.add(name)
        required = {
            "[Content_Types].xml",
            "_rels/.rels",
            "xl/workbook.xml",
            "xl/_rels/workbook.xml.rels",
        }
        if not required <= names:
            _reject()
        if (
            sum(
                name.startswith("xl/worksheets/") and name.endswith(".xml")
                for name in names
            )
            > limits.worksheets
        ):
            _reject("DOCUMENT_LIMIT_EXCEEDED")
        # No extractall: archive paths are only identifiers, never filesystem paths.
        parts = _Parts(archive, limits)
        types = parts.read("[Content_Types].xml")
        if types.tag != f"{{{CT_NS}}}Types":
            _reject()
        overrides = {}
        for entry in types:
            if entry.tag == f"{{{CT_NS}}}Override":
                overrides[entry.get("PartName", "").lstrip("/")] = entry.get(
                    "ContentType", ""
                )
        if overrides.get("xl/workbook.xml") not in WORKBOOK_TYPES:
            _reject()
        package = _relationships(parts.read("_rels/.rels"), "", names)
        if (f"{DOC_REL_NS}/officeDocument", "xl/workbook.xml") not in package.values():
            _reject()
        relations = _relationships(
            parts.read("xl/_rels/workbook.xml.rels"), "xl/workbook.xml", names
        )
        workbook = parts.read("xl/workbook.xml")
        if workbook.tag != f"{{{SHEET_NS}}}workbook":
            _reject()
        sheets = workbook.find(f"{{{SHEET_NS}}}sheets")
        if sheets is None or not len(sheets):
            _reject()
        assert sheets is not None
        destinations = set()
        worksheets = 0
        for sheet in sheets:
            relation = relations.get(sheet.get(f"{{{DOC_REL_NS}}}id", ""))
            if relation is None:
                _reject()
            assert relation is not None
            destination = relation[1]
            if destination in destinations:
                _reject()
            destinations.add(destination)
            if relation[0] != f"{DOC_REL_NS}/worksheet":
                # A chart, dialog or macro sheet: kept, never read.
                continue
            worksheets += 1
            if worksheets > limits.worksheets:
                _reject("DOCUMENT_LIMIT_EXCEEDED")
            if overrides.get(destination) != WORKSHEET_TYPE:
                _reject()
            if (
                parts.read(destination, worksheet=True).tag
                != f"{{{SHEET_NS}}}worksheet"
            ):
                _reject()
        if not worksheets:
            _reject()
        # The styles and shared strings the readers open, by relationship or
        # at the place Excel writes them.
        for kind, destination in relations.values():
            if kind in READ_RELATIONS:
                parts.read(destination)
        if "xl/sharedStrings.xml" in names:
            parts.read("xl/sharedStrings.xml")


class _Discard:
    """xlrd's log: its notes may quote the file, so they go nowhere."""

    def write(self, _text: str) -> None:
        pass

    def flush(self) -> None:
        pass


def open_xls(content: bytes, limits: ValidationLimits) -> xlrd.book.Book:
    """An Excel 97-2003 workbook, opened by xlrd within the limits.

    xlrd reads the BIFF records of the workbook stream only: the VBA project
    and any other stream of the file are never read, macro and chart sheets
    are skipped, formulas are never evaluated (a formula cell holds its stored
    result) and links to other workbooks are never opened."""
    try:
        book = xlrd.open_workbook(
            file_contents=content,
            formatting_info=True,
            # Each row only as long as its last cell, not the widest row.
            ragged_rows=True,
            logfile=_Discard(),
        )
    except xlrd.XLRDError as exc:
        reason = str(exc)
        if "encrypted" in reason:
            raise DocumentError("ENCRYPTED_DOCUMENT") from exc
        if "Can't find workbook" in reason:
            # Another OLE file, such as an encrypted XLSX.
            raise DocumentError("ENCRYPTED_OR_UNSUPPORTED_DOCUMENT") from exc
        raise DocumentError("DOCUMENT_UNREADABLE") from exc
    except Exception as exc:
        # A broken file fails anywhere inside xlrd; its text may quote the file.
        raise DocumentError("DOCUMENT_UNREADABLE") from exc
    if not book.nsheets:
        _reject()
    if book.nsheets > limits.worksheets:
        _reject("DOCUMENT_LIMIT_EXCEEDED")
    empty = (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK)
    filled = 0
    for sheet in book.sheets():
        if sheet.nrows > limits.rows or sheet.ncols > limits.columns:
            _reject("DOCUMENT_LIMIT_EXCEEDED")
        for index in range(sheet.nrows):
            filled += sum(kind not in empty for kind in sheet.row_types(index))
        if filled > limits.cells:
            _reject("DOCUMENT_LIMIT_EXCEEDED")
    return book
