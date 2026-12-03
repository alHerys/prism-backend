"""All files are constructed independently; no procurement source data."""

import io
import zipfile
from dataclasses import replace

import pytest
from pypdf import PdfWriter

from app.modules.documents.contracts import DocumentError
from app.modules.documents.infrastructure.validation import (
    CT_NS,
    DOC_REL_NS,
    REL_NS,
    SHEET_NS,
    WORKBOOK_TYPE,
    WORKSHEET_TYPE,
    XLSX_MIME,
    ValidationLimits,
    decode_filename,
    file_kind,
    spreadsheet_kind,
    validate_content,
)
from tests.linked_workbook import linked_workbook
from tests.xls_builder import XlsSheet, make_xls


def make_pdf(*, encrypted=False, pages=1):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=100, height=100)
    if encrypted:
        writer.encrypt("")
    output = io.BytesIO()
    writer.write(output)
    writer.close()
    return output.getvalue()


def workbook_parts(
    *,
    sheet_body=(
        '<dimension ref="A1"/><sheetData><row r="1">'
        '<c r="A1"><v>7</v></c></row></sheetData>'
    ),
    external=False,
):
    parts = {
        "[Content_Types].xml": (
            f'<Types xmlns="{CT_NS}">'
            f'<Override PartName="/xl/workbook.xml" ContentType="{WORKBOOK_TYPE}"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            f'ContentType="{WORKSHEET_TYPE}"/></Types>'
        ),
        "_rels/.rels": (
            f'<Relationships xmlns="{REL_NS}"><Relationship Id="r1" '
            f'Type="{DOC_REL_NS}/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>'
        ),
        "xl/workbook.xml": (
            f'<workbook xmlns="{SHEET_NS}" xmlns:r="{DOC_REL_NS}">'
            '<sheets><sheet name="Fictional" sheetId="1" r:id="r1"/>'
            "</sheets></workbook>"
        ),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{REL_NS}"><Relationship Id="r1" '
            f'Type="{DOC_REL_NS}/worksheet" '
            'Target="worksheets/sheet1.xml"/></Relationships>'
        ),
        "xl/worksheets/sheet1.xml": (
            f'<worksheet xmlns="{SHEET_NS}">{sheet_body}</worksheet>'
        ),
    }
    if external:
        parts["xl/_rels/workbook.xml.rels"] = parts[
            "xl/_rels/workbook.xml.rels"
        ].replace(
            "</Relationships>",
            (
                f'<Relationship Id="e1" Type="{DOC_REL_NS}/externalLink" '
                'Target="externalLinks/externalLink1.xml"/></Relationships>'
            ),
        )
        parts["xl/externalLinks/externalLink1.xml"] = (
            f'<externalLink xmlns="{SHEET_NS}" xmlns:r="{DOC_REL_NS}">'
            '<externalBook r:id="e1"><sheetNames><sheetName val="Fictional"/>'
            "</sheetNames></externalBook></externalLink>"
        )
        kinds = (
            "externalLinkPath",
            "externalLinkPathLongPath",
            "xlLibrary",
            "xlPathMissing",
            "xlStartup",
        )
        links = "".join(
            (
                f'<Relationship Id="e{i}" Type="{DOC_REL_NS}/{kind}" '
                'Target="file:///fictional/source.xlsx" TargetMode="External"/>'
            )
            for i, kind in enumerate(kinds)
        )
        parts["xl/externalLinks/_rels/externalLink1.xml.rels"] = (
            f'<Relationships xmlns="{REL_NS}">{links}</Relationships>'
        )
    return parts


def make_xlsx(parts=None):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, value in (parts if parts is not None else workbook_parts()).items():
            archive.writestr(name, value)
    return output.getvalue()


@pytest.mark.parametrize("value", ("test.pdf", "..%2F..%2Ftest.pdf", "%E2%82%AC.xlsx"))
def test_bounded_filename_metadata(value):
    assert decode_filename(value)


@pytest.mark.parametrize(
    "value",
    (
        "",
        "%",
        "%Q1",
        "%FF",
        "%00.pdf",
        "%0D.pdf",
        "%0A.pdf",
        "%7F.pdf",
        "a" * 2049,
        "a" * 256 + ".pdf",
        "é.pdf",
    ),
)
def test_invalid_filename(value):
    with pytest.raises(DocumentError, match="INVALID_DOCUMENT_FILENAME"):
        decode_filename(value)


@pytest.mark.parametrize(
    "name,mime",
    [
        ("x.pdf", "text/plain"),
        ("x.exe", "application/pdf"),
        ("x.xlsx", "application/pdf"),
    ],
)
def test_extension_mime_must_match(name, mime):
    with pytest.raises(DocumentError) as error:
        file_kind(name, mime)
    assert error.value.status == 415


def test_valid_pdf_and_xlsx():
    validate_content(make_pdf(), "pdf", ValidationLimits())
    validate_content(make_xlsx(), "xlsx", ValidationLimits())


@pytest.mark.parametrize(
    "content,extension,code",
    [
        (b"", "pdf", "EMPTY_DOCUMENT"),
        (b"not pdf", "pdf", "DOCUMENT_TYPE_MISMATCH"),
        (b"%PDF-1.7\ncorrupt", "pdf", "DOCUMENT_UNREADABLE"),
        (b"PK\x03\x04bad", "xlsx", "DOCUMENT_UNREADABLE"),
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "xlsx", "DOCUMENT_UNREADABLE"),
        (b"Nama;Harga\n", "xls", "DOCUMENT_TYPE_MISMATCH"),
    ],
)
def test_invalid_content(content, extension, code):
    with pytest.raises(DocumentError, match=code):
        validate_content(content, extension, ValidationLimits())


def test_encrypted_pdf_and_page_bounds():
    with pytest.raises(DocumentError, match="ENCRYPTED_DOCUMENT"):
        validate_content(make_pdf(encrypted=True), "pdf", ValidationLimits())
    with pytest.raises(DocumentError, match="DOCUMENT_LIMIT_EXCEEDED"):
        validate_content(
            make_pdf(pages=2), "pdf", replace(ValidationLimits(), pdf_pages=1)
        )


def macro_parts():
    """A workbook with a VBA project and an XLM macro sheet, as an XLSM has."""
    parts = workbook_parts()
    parts["xl/vbaProject.bin"] = b"\xd0\xcf\x11\xe0 Sub Auto_Open(): End Sub"
    parts["xl/macrosheets/sheet2.xml"] = (
        '<xm:macrosheet xmlns:xm="http://schemas.microsoft.com/office/excel/2006/main">'
        "</xm:macrosheet>"
    )
    parts["[Content_Types].xml"] = (
        parts["[Content_Types].xml"]
        .replace(WORKBOOK_TYPE, "application/vnd.ms-excel.sheet.macroEnabled.main+xml")
        .replace(
            "</Types>",
            '<Default Extension="bin" '
            'ContentType="application/vnd.ms-office.vbaProject"/>'
            '<Override PartName="/xl/macrosheets/sheet2.xml" '
            'ContentType="application/vnd.ms-excel.macrosheet+xml"/></Types>',
        )
    )
    parts["xl/_rels/workbook.xml.rels"] = parts["xl/_rels/workbook.xml.rels"].replace(
        "</Relationships>",
        '<Relationship Id="v1" Type="http://schemas.microsoft.com/office/2006/'
        'relationships/vbaProject" Target="vbaProject.bin"/>'
        '<Relationship Id="m1" Type="http://schemas.microsoft.com/office/2006/'
        'relationships/xlMacrosheet" Target="macrosheets/sheet2.xml"/>'
        "</Relationships>",
    )
    parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(
        "</sheets>", '<sheet name="Makro1" sheetId="2" r:id="m1"/></sheets>'
    )
    return parts


@pytest.mark.parametrize("extension", ("xlsm", "xlsx"))
def test_a_macro_workbook_is_accepted_under_either_name(extension):
    validate_content(make_xlsx(macro_parts()), extension, ValidationLimits())


def test_a_workbook_of_chart_and_macro_sheets_only_is_refused():
    parts = macro_parts()
    parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(
        '<sheet name="Fictional" sheetId="1" r:id="r1"/>', ""
    )
    with pytest.raises(DocumentError, match="DOCUMENT_UNREADABLE"):
        validate_content(make_xlsx(parts), "xlsm", ValidationLimits())


@pytest.mark.parametrize(
    "name,expected",
    [
        ("OE.xlsx", ("xlsx", XLSX_MIME)),
        ("OE Lama.XLS", ("xls", "application/vnd.ms-excel")),
        ("OE.xlsm", ("xlsm", "application/vnd.ms-excel.sheet.macroEnabled.12")),
    ],
)
def test_the_three_spreadsheet_formats(name, expected):
    assert spreadsheet_kind(name) == expected


@pytest.mark.parametrize("name", ("OE.csv", "OE.xlsb", "OE.ods", "OE.pdf"))
def test_other_spreadsheet_formats_are_not_accepted(name):
    with pytest.raises(DocumentError, match="UNSUPPORTED_DOCUMENT"):
        spreadsheet_kind(name)


def test_external_relationships_and_formulas_are_inert(monkeypatch):
    import urllib.request

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: pytest.fail("External fetch")
    )
    parts = workbook_parts(
        external=True,
        sheet_body='<sheetData><row r="1"><c r="A1"><f>WEBSERVICE("https://example.invalid")</f><v>3</v></c></row></sheetData>',
    )
    content = make_xlsx(parts)
    validate_content(content, "xlsx", ValidationLimits())
    assert b"WEBSERVICE" in zipfile.ZipFile(io.BytesIO(content)).read(
        "xl/worksheets/sheet1.xml"
    )


def test_formatted_empty_cells_to_the_edge_of_the_grid_are_accepted():
    body = (
        '<dimension ref="A1:XFD1048576"/><sheetData><row r="1">'
        '<c r="A1"><v>7</v></c><c r="XFD1" s="1"/></row>'
        + "".join(
            f'<row r="{r}" s="1" customFormat="1"><c r="A{r}" s="1"/></row>'
            for r in range(2, 3000)
        )
        + '<row r="1048576"><c r="XFD1048576" s="1"/></row></sheetData>'
    )
    validate_content(
        make_xlsx(workbook_parts(sheet_body=body)),
        "xlsx",
        replace(ValidationLimits(), cells=1),
    )


@pytest.mark.parametrize("kind", ("dimension", "row", "cell", "cells"))
def test_actual_worksheet_bounds(kind):
    bodies = {
        "dimension": '<dimension ref="A1:XFE1"/>',
        "row": '<sheetData><row r="1048577"/></sheetData>',
        "cell": '<sheetData><row r="1"><c r="XFE1"/></row></sheetData>',
        "cells": (
            '<sheetData><row r="1"><c r="A1"><v>1</v></c>'
            '<c r="B1"><f>A1</f></c></row></sheetData>'
        ),
    }
    with pytest.raises(DocumentError, match="DOCUMENT_LIMIT_EXCEEDED"):
        validate_content(
            make_xlsx(workbook_parts(sheet_body=bodies[kind])),
            "xlsx",
            replace(ValidationLimits(), cells=1),
        )


@pytest.mark.parametrize(
    "setting,value",
    [
        ("zip_entries", 4),
        ("entry_bytes", 50),
        ("expanded_bytes", 500),
        ("xml_nodes", 2),
        ("xml_depth", 2),
    ],
)
def test_zip_xml_budgets(setting, value):
    with pytest.raises(DocumentError, match="DOCUMENT_LIMIT_EXCEEDED"):
        validate_content(
            make_xlsx(), "xlsx", replace(ValidationLimits(), **{setting: value})
        )


@pytest.mark.parametrize(
    "mutation",
    (
        "traversal",
        "duplicate",
        "dtd",
        "missing",
        "broken_xml",
        "broken_relationship",
        "unknown_internal",
    ),
)
def test_corrupt_or_unsafe_ooxml(mutation):
    parts = workbook_parts()
    if mutation == "traversal":
        parts["../escape.xml"] = "<a/>"
    elif mutation == "dtd":
        parts["xl/workbook.xml"] = (
            '<!DOCTYPE a [<!ENTITY x "boom">]>' + parts["xl/workbook.xml"]
        )
    elif mutation == "missing":
        del parts["xl/workbook.xml"]
    elif mutation == "broken_xml":
        parts["xl/workbook.xml"] = "<workbook"
    elif mutation == "broken_relationship":
        parts["xl/_rels/workbook.xml.rels"] = parts[
            "xl/_rels/workbook.xml.rels"
        ].replace('Id="r1"', 'Id=""')
    elif mutation == "unknown_internal":
        parts["xl/_rels/workbook.xml.rels"] = parts[
            "xl/_rels/workbook.xml.rels"
        ].replace("worksheets/sheet1.xml", "unknown.xml")
    content = make_xlsx(parts)
    if mutation == "duplicate":
        output = io.BytesIO(content)
        with zipfile.ZipFile(output, "a") as archive:
            with pytest.warns(UserWarning):
                archive.writestr("xl/workbook.xml", parts["xl/workbook.xml"])
        content = output.getvalue()
    with pytest.raises(DocumentError):
        validate_content(content, "xlsx", ValidationLimits())


def test_large_inert_link_package_fits_new_entry_budget():
    parts = workbook_parts()
    for i in range(650):
        parts[f"xl/externalLinks/externalLink{i}.xml"] = (
            f'<externalLink xmlns="{SHEET_NS}"/>'
        )
        parts[f"xl/externalLinks/_rels/externalLink{i}.xml.rels"] = (
            f'<Relationships xmlns="{REL_NS}">'
            f'<Relationship Id="e1" Type="{DOC_REL_NS}/externalLinkPath" '
            'Target="file:///fictional/missing.xlsx" TargetMode="External"/>'
            "</Relationships>"
        )
    content = make_xlsx(parts)
    assert len(zipfile.ZipFile(io.BytesIO(content)).infolist()) == 1305
    validate_content(content, "xlsx", ValidationLimits())
    with pytest.raises(DocumentError, match="DOCUMENT_LIMIT_EXCEEDED"):
        validate_content(content, "xlsx", replace(ValidationLimits(), zip_entries=1000))


def opened_parts(monkeypatch) -> list[str]:
    """The names of the archive parts opened from now on."""
    opened = []
    open_part = zipfile.ZipFile.open

    def recording(self, name, *args, **kwargs):
        opened.append(getattr(name, "filename", name))
        return open_part(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", recording)
    return opened


def test_expanded_zip_bounds_checked_before_deep_read(monkeypatch):
    parts = workbook_parts(
        sheet_body="<sheetData>" + "<row/>" * 20_000 + "</sheetData>"
    )
    content = make_xlsx(parts)
    opened = opened_parts(monkeypatch)
    with pytest.raises(DocumentError, match="DOCUMENT_LIMIT_EXCEEDED"):
        validate_content(
            content, "xlsx", replace(ValidationLimits(), expanded_bytes=20_000)
        )
    assert "xl/worksheets/sheet1.xml" not in opened


FIFTY_MIB = 50 * 1024 * 1024


def test_a_50_mib_workbook_made_large_by_its_link_caches_is_accepted(monkeypatch):
    content = linked_workbook(make_xlsx(), FIFTY_MIB)
    archive = zipfile.ZipFile(io.BytesIO(content))
    limits = ValidationLimits()
    # Over every bound a whole file had before: entries, expanded and per part.
    assert len(archive.infolist()) > 4096
    assert sum(entry.file_size for entry in archive.infolist()) > limits.expanded_bytes
    assert max(entry.file_size for entry in archive.infolist()) > limits.entry_bytes
    opened = opened_parts(monkeypatch)

    validate_content(content, "xlsx", limits)

    # The link caches and the picture are kept, never opened.
    assert sorted(opened) == sorted(
        [
            "[Content_Types].xml",
            "_rels/.rels",
            "xl/_rels/workbook.xml.rels",
            "xl/workbook.xml",
            "xl/worksheets/sheet1.xml",
        ]
    )


def parts_read(part: str, body: str) -> dict:
    """A workbook whose `part` (one PRISM reads) holds `body`."""
    parts = workbook_parts()
    relations = {
        "xl/styles.xml": "styles",
        "xl/sharedStrings.xml": "sharedStrings",
    }
    if part in relations:
        parts["xl/_rels/workbook.xml.rels"] = parts[
            "xl/_rels/workbook.xml.rels"
        ].replace(
            "</Relationships>",
            f'<Relationship Id="p1" Type="{DOC_REL_NS}/{relations[part]}" '
            f'Target="{part.removeprefix("xl/")}"/></Relationships>',
        )
        parts[part] = body
    elif part == "xl/workbook.xml":
        parts[part] = parts[part].replace("</workbook>", f"{body}</workbook>")
    else:
        parts[part] = parts[part].replace("</worksheet>", f"{body}</worksheet>")
    return parts


@pytest.mark.parametrize(
    "part",
    (
        "xl/worksheets/sheet1.xml",
        "xl/workbook.xml",
        "xl/styles.xml",
        "xl/sharedStrings.xml",
    ),
)
def test_the_parts_prism_reads_keep_their_limits(part):
    body = (
        f'<sst xmlns="{SHEET_NS}">' + "<si><t>Uraian</t></si>" * 600 + "</sst>"
        if part == "xl/sharedStrings.xml"
        else f'<styleSheet xmlns="{SHEET_NS}">' + "<x/>" * 2_000 + "</styleSheet>"
        if part == "xl/styles.xml"
        else "<extLst>" + "<ext/>" * 2_000 + "</extLst>"
    )
    content = make_xlsx(parts_read(part, body))
    validate_content(content, "xlsx", ValidationLimits())
    for limit in (
        {"entry_bytes": 5_000},
        {"expanded_bytes": 9_000},
        {"xml_nodes": 1_000},
    ):
        with pytest.raises(DocumentError, match="DOCUMENT_LIMIT_EXCEEDED"):
            validate_content(content, "xlsx", replace(ValidationLimits(), **limit))


def test_parts_prism_does_not_read_are_neither_opened_nor_counted(monkeypatch):
    parts = workbook_parts(external=True)
    parts["xl/externalLinks/externalLink1.xml"] = "<broken" + "x" * 100_000
    parts["xl/media/image1.png"] = b"\x89PNG" + b"x" * 100_000
    parts["xl/calcChain.xml"] = "<calcChain" + "<c/>" * 50_000
    content = make_xlsx(parts)
    opened = opened_parts(monkeypatch)

    validate_content(
        content,
        "xlsx",
        replace(ValidationLimits(), entry_bytes=5_000, expanded_bytes=9_000),
    )

    assert not any(
        name.startswith(("xl/externalLinks/", "xl/media/", "xl/calcChain"))
        for name in opened
    )


def test_the_entry_count_is_bounded_before_the_archive_is_opened(monkeypatch):
    parts = workbook_parts()
    for i in range(40):
        parts[f"xl/media/image{i}.png"] = b"\x89PNG"
    content = make_xlsx(parts)

    def must_not_open(*args, **kwargs):
        pytest.fail("Archive opened before its entries were counted")

    monkeypatch.setattr(zipfile, "ZipFile", must_not_open)
    with pytest.raises(DocumentError, match="DOCUMENT_LIMIT_EXCEEDED"):
        validate_content(content, "xlsx", replace(ValidationLimits(), zip_entries=40))


def test_encrypted_zip_flag_rejected_before_read():
    content = bytearray(make_xlsx())
    content[6] |= 1
    central = content.index(b"PK\x01\x02")
    content[central + 8] |= 1
    with pytest.raises(DocumentError, match="ENCRYPTED_DOCUMENT"):
        validate_content(bytes(content), "xlsx", ValidationLimits())


@pytest.mark.parametrize("kind", ("symlink", "unsupported_compression", "crc"))
def test_zip_entry_integrity(kind):
    import stat

    parts = workbook_parts()
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as archive:
        for name, value in parts.items():
            archive.writestr(name, value)
        if kind == "symlink":
            entry = zipfile.ZipInfo("custom/link")
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(entry, "../../source")
        elif kind == "unsupported_compression":
            archive.writestr(
                "custom/data.bin", b"harmless", compress_type=zipfile.ZIP_BZIP2
            )
    content = output.getvalue()
    if kind == "crc":
        content = content.replace(b"Fictional", b"FictXonal", 1)
    with pytest.raises(DocumentError):
        validate_content(content, "xlsx", ValidationLimits())


def test_worksheet_count_bound_before_deep_read(monkeypatch):
    parts = workbook_parts()
    for i in range(2, 34):
        parts[f"xl/worksheets/sheet{i}.xml"] = f'<worksheet xmlns="{SHEET_NS}"/>'
    content = make_xlsx(parts)

    def must_not_read(*args, **kwargs):
        pytest.fail("Worksheet deep read before count bound")

    monkeypatch.setattr(zipfile.ZipFile, "open", must_not_read)
    with pytest.raises(DocumentError, match="DOCUMENT_LIMIT_EXCEEDED"):
        validate_content(content, "xlsx", ValidationLimits())


@pytest.mark.parametrize(
    "part,kind",
    [("_rels/.rels", "officeDocument"), ("xl/_rels/workbook.xml.rels", "worksheet")],
)
def test_required_relationship_type_cannot_be_spoofed(part, kind):
    parts = workbook_parts(external=True)
    parts[part] = parts[part].replace(f"/{kind}", "/unrelated")
    with pytest.raises(DocumentError, match="DOCUMENT_UNREADABLE"):
        validate_content(make_xlsx(parts), "xlsx", ValidationLimits())


# --- Excel 97-2003 ---------------------------------------------------------------


def test_an_xls_with_macros_and_a_chart_is_accepted():
    content = make_xls(
        XlsSheet("RAB", cells={(0, 0): "Uraian", (1, 1): 7.0}, blanks=((2, 0),)),
        XlsSheet("Grafik", kind=2),
        XlsSheet("Makro1", kind=1, cells={(0, 0): "Makro"}),
        vba_project=True,
    )
    validate_content(content, "xls", ValidationLimits())
    # Its name does not decide its format.
    validate_content(content, "xlsx", ValidationLimits())
    validate_content(make_xlsx(), "xls", ValidationLimits())


def two_sheet_xls():
    # Three cells that hold something and one formatted empty cell.
    return make_xls(
        XlsSheet("RAB", cells={(0, 0): "Uraian", (0, 1): 7.0}, blanks=((5, 5),)),
        XlsSheet("Rekap", cells={(0, 0): "Total"}),
    )


def test_xls_limits_count_only_cells_that_hold_something():
    validate_content(two_sheet_xls(), "xls", replace(ValidationLimits(), cells=3))


@pytest.mark.parametrize("limits", ({"cells": 2}, {"worksheets": 1}))
def test_xls_over_its_cell_or_worksheet_limit_is_refused(limits):
    with pytest.raises(DocumentError, match="DOCUMENT_LIMIT_EXCEEDED"):
        validate_content(two_sheet_xls(), "xls", replace(ValidationLimits(), **limits))


def test_an_encrypted_xls_is_refused():
    content = make_xls(XlsSheet("RAB", cells={(0, 0): "Uraian"}), encrypted=True)
    with pytest.raises(DocumentError, match="ENCRYPTED_DOCUMENT"):
        validate_content(content, "xls", ValidationLimits())
