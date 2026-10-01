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
    ValidationLimits,
    decode_filename,
    file_kind,
    validate_content,
)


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
        (
            b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
            "xlsx",
            "ENCRYPTED_OR_UNSUPPORTED_DOCUMENT",
        ),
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


@pytest.mark.parametrize(
    "mutation", ("vba_part", "macro_content", "macro_relation", "xlm_content")
)
def test_renamed_macro_workbook(mutation):
    parts = workbook_parts()
    if mutation == "vba_part":
        parts["xl/vbaProject.bin"] = b"fake"
    elif mutation == "macro_content":
        parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
            WORKBOOK_TYPE, "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
        )
    elif mutation == "xlm_content":
        parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
            WORKSHEET_TYPE, "application/vnd.ms-excel.macrosheet+xml"
        )
    else:
        parts["xl/_rels/workbook.xml.rels"] = parts[
            "xl/_rels/workbook.xml.rels"
        ].replace("/worksheet", "/vbaProject")
    with pytest.raises(DocumentError, match="MACRO_DOCUMENT"):
        validate_content(make_xlsx(parts), "xlsx", ValidationLimits())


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


@pytest.mark.parametrize("kind", ("dimension", "row", "cell", "cells"))
def test_actual_worksheet_bounds(kind):
    bodies = {
        "dimension": '<dimension ref="A1:XFE1"/>',
        "row": '<sheetData><row r="100001"/></sheetData>',
        "cell": '<sheetData><row r="1"><c r="IW1"/></row></sheetData>',
        "cells": '<sheetData><row r="1"><c r="A1"/><c r="B1"/></row></sheetData>',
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


def test_expanded_zip_bounds_checked_before_deep_read(monkeypatch):
    parts = workbook_parts()
    parts["untrusted.bin"] = b"x" * 100_000
    content = make_xlsx(parts)

    def must_not_read(*args, **kwargs):
        pytest.fail("Archive deep-read before metadata bounds")

    monkeypatch.setattr(zipfile.ZipFile, "open", must_not_read)
    with pytest.raises(DocumentError, match="DOCUMENT_LIMIT_EXCEEDED"):
        validate_content(
            content, "xlsx", replace(ValidationLimits(), expanded_bytes=20_000)
        )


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
