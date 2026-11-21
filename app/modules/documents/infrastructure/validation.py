"""Bounded structural validation only. Never calculate, extract, or fetch links."""

import io
import posixpath
import re
import stat
import unicodedata
import zipfile
from dataclasses import dataclass
from urllib.parse import unquote_to_bytes
from xml.etree.ElementTree import Element

from defusedxml import ElementTree
from pypdf import PdfReader

from ..contracts import DocumentError

PDF_MIME = "application/pdf"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
DOC_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
WORKBOOK_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
)
WORKSHEET_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
)
CELL = re.compile(r"([A-Z]{1,3})([1-9][0-9]*)\Z")


@dataclass(frozen=True)
class ValidationLimits:
    zip_entries: int = 4096
    expanded_bytes: int = 50 * 1024 * 1024
    entry_bytes: int = 10 * 1024 * 1024
    worksheets: int = 32
    rows: int = 100_000
    columns: int = 256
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
        else:
            if not content.startswith(b"PK\x03\x04"):
                # OOXML encryption uses an OLE compound container, not a ZIP.
                if content.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
                    _reject("ENCRYPTED_OR_UNSUPPORTED_DOCUMENT")
                raise DocumentError("DOCUMENT_TYPE_MISMATCH", 415)
            _validate_xlsx(content, limits)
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
    # Bound digit length before integer conversion.
    if len(match[2]) > 6:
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
                    if not value.isascii() or not value.isdigit() or len(value) > 6:
                        _reject()
                    if not 1 <= int(value) <= limits.rows:
                        _reject("DOCUMENT_LIMIT_EXCEEDED")
                elif element.tag == f"{{{SHEET_NS}}}c":
                    _coordinate(element.get("r", ""), limits)
                    cells += 1
                    if cells > limits.cells:
                        _reject("DOCUMENT_LIMIT_EXCEEDED")
        else:
            depth -= 1
            if worksheet:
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
        if any(term in kind.casefold() for term in ("vba", "macro", "xlm")):
            _reject("MACRO_DOCUMENT")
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


def _validate_xlsx(content: bytes, limits: ValidationLimits) -> None:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        entries = archive.infolist()
        if len(entries) > limits.zip_entries:
            _reject("DOCUMENT_LIMIT_EXCEEDED")
        names = set()
        total = 0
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
            total += entry.file_size
            if entry.file_size > limits.entry_bytes or total > limits.expanded_bytes:
                _reject("DOCUMENT_LIMIT_EXCEEDED")
            if any(term in name.casefold() for term in ("vbaproject", "macrosheet")):
                _reject("MACRO_DOCUMENT")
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
        xml_parts = {}
        cell_count = expanded = 0
        for entry in entries:
            if entry.is_dir():
                continue
            with archive.open(entry) as stream:
                data = stream.read(limits.entry_bytes + 1)
            expanded += len(data)
            if len(data) > limits.entry_bytes or expanded > limits.expanded_bytes:
                _reject("DOCUMENT_LIMIT_EXCEEDED")
            if entry.filename.endswith((".xml", ".rels")):
                sheet = entry.filename.startswith(
                    "xl/worksheets/"
                ) and entry.filename.endswith(".xml")
                root, count = _xml(data, limits, worksheet=sheet)
                cell_count += count
                if cell_count > limits.cells:
                    _reject("DOCUMENT_LIMIT_EXCEEDED")
                xml_parts[entry.filename] = root
        types = xml_parts["[Content_Types].xml"]
        if types.tag != f"{{{CT_NS}}}Types":
            _reject()
        overrides = {}
        for entry in types:
            kind = entry.get("ContentType", "")
            if any(term in kind.casefold() for term in ("macro", "vba", "xlm")):
                _reject("MACRO_DOCUMENT")
            if entry.tag == f"{{{CT_NS}}}Override":
                overrides[entry.get("PartName", "").lstrip("/")] = kind
        if overrides.get("xl/workbook.xml") != WORKBOOK_TYPE:
            _reject()
        relationships = {}
        for name, root in xml_parts.items():
            if name.endswith(".rels"):
                source = (
                    "" if name == "_rels/.rels" else name.replace("/_rels/", "/")[:-5]
                )
                relationships[name] = _relationships(root, source, names)
        if (f"{DOC_REL_NS}/officeDocument", "xl/workbook.xml") not in relationships[
            "_rels/.rels"
        ].values():
            _reject()
        workbook = xml_parts["xl/workbook.xml"]
        if workbook.tag != f"{{{SHEET_NS}}}workbook":
            _reject()
        sheets = workbook.find(f"{{{SHEET_NS}}}sheets")
        if sheets is None or not len(sheets):
            _reject()
        assert sheets is not None
        if len(sheets) > limits.worksheets:
            _reject("DOCUMENT_LIMIT_EXCEEDED")
        destinations = set()
        for sheet in sheets:
            reference = sheet.get(f"{{{DOC_REL_NS}}}id", "")
            relation = relationships["xl/_rels/workbook.xml.rels"].get(reference)
            if relation is None or relation[0] != f"{DOC_REL_NS}/worksheet":
                _reject()
            destination = relation[1]
            if destination in destinations:
                _reject()
            destinations.add(destination)
            if overrides.get(destination) != WORKSHEET_TYPE:
                _reject()
            if (
                xml_parts.get(destination) is None
                or xml_parts[destination].tag != f"{{{SHEET_NS}}}worksheet"
            ):
                _reject()
