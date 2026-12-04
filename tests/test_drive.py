"""Folder Pengadaan through the HTTP API (data-contracts §19, DEC-025), against
PostgreSQL, with an in-memory Drive (`tests/drive_fake.py`). Every file and
name is invented; nothing leaves the machine."""

import asyncio
import functools
import hashlib
import time

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.modules.documents.infrastructure.validation import DOC_REL_NS, SHEET_NS
from app.modules.drive.contracts import (
    PDF_MIME,
    SHEET_MIME,
    XLS_MIME,
    XLSM_MIME,
    XLSX_MIME,
)
from app.modules.extraction.contracts import (
    ExtractionFailed,
    FormA5Candidate,
    ProviderOutput,
)
from tests.drive_fake import FakeDrive
from tests.stored_files import post_pdf
from tests.test_document_validation import make_xlsx, workbook_parts
from tests.test_spreadsheet_documents import FIX, SHEET
from tests.test_spreadsheet_reading import RAB, macro_sheet, workbook
from tests.test_stored_documents import HTTPS, PROCUREMENT, blank_pdf, code, figure
from tests.xls_builder import XlsSheet, make_xls

LINK = "https://drive.google.com/drive/folders/folder-a"


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@functools.cache
def book(*sheets: str, marker: str = "", rows: tuple[str, ...] = ()) -> bytes:
    """The same bytes on every call: a ZIP written now carries the current time.
    Each of `rows` is one text cell on its own row of the first sheet, kept in
    the shared strings as Excel writes them; a blank one leaves an empty row."""
    if rows:
        cells = "".join(
            f'<row r="{n}"><c r="B{n}" t="s"><v>{n - 1}</v></c></row>'
            for n, _ in enumerate(rows, 1)
        )
        parts = workbook_parts(
            sheet_body=(
                f'<dimension ref="B1:B{len(rows)}"/><sheetData>{cells}</sheetData>'
            )
        )
        strings = "".join(f"<si><t>{_escape(text)}</t></si>" for text in rows)
        parts["xl/sharedStrings.xml"] = (
            f'<sst xmlns="{SHEET_NS}" count="{len(rows)}">{strings}</sst>'
        )
        parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
            "</Types>",
            '<Override PartName="/xl/sharedStrings.xml" ContentType="application/'
            'vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/></Types>',
        )
        parts["xl/_rels/workbook.xml.rels"] = parts[
            "xl/_rels/workbook.xml.rels"
        ].replace(
            "</Relationships>",
            f'<Relationship Id="r9" Type="{DOC_REL_NS}/sharedStrings" '
            'Target="sharedStrings.xml"/></Relationships>',
        )
    else:
        parts = workbook_parts()
    names = sheets or ("RAB",)
    parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(
        '<sheet name="Fictional" sheetId="1" r:id="r1"/>',
        '<sheet name="' + names[0] + '" sheetId="1" r:id="r1"/>',
    )
    parts["docProps/fictional.xml"] = f"<p>{marker or '-'.join(names)}</p>"
    return make_xlsx(parts)


def a5(vendor: str | None) -> bytes:
    """A blank PDF; the fake reader below finds `vendor` on it."""
    return blank_pdf(marker=f"A5 {vendor}")


class NamedReader:
    """Reads the Vendor name a test put in the PDF's title; None fails."""

    name = "fake"

    def __init__(self):
        self.vendors: dict[str, str | None] = {}

    def knows(self, content: bytes, vendor: str | None) -> bytes:
        self.vendors[hashlib.sha256(content).hexdigest()] = vendor
        return content

    async def extract(self, content: bytes) -> ProviderOutput:
        vendor = self.vendors.get(hashlib.sha256(content).hexdigest())
        if vendor is None:
            raise ExtractionFailed("UNSUPPORTED_LAYOUT")
        return ProviderOutput(
            candidate=FormA5Candidate.model_validate(
                {
                    "vendor_name": vendor,
                    "vendor_quote": f"Nama: {vendor}",
                    "hpb": figure("1000", "1.000"),
                    "hpj": figure("2000", "2.000"),
                    "knb": figure("50", "50"),
                    "tkdn_barang": figure("0.4", "40%"),
                    "tkdn_jasa": figure("0.6", "60%"),
                }
            )
        )


class LineFinder:
    """Finds the Vendor on the line a test marked "Penyedia: <name>"; records
    every piece of the workbook it was given."""

    def __init__(self):
        self.calls: list[list[str]] = []

    async def find_vendor(self, lines: list[str]) -> str | None:
        self.calls.append(lines)
        for line in lines:
            if line.startswith("Penyedia: "):
                return line.removeprefix("Penyedia: ")
        return None


@pytest.fixture
def finder():
    return LineFinder()


@pytest.fixture
def drive():
    fake = FakeDrive()
    fake.folder("folder-a", "Perbaikan Dermaga Fiktif")
    return fake


@pytest.fixture
def reader():
    return NamedReader()


@pytest.fixture
def application(database, tmp_path, drive, reader, finder):
    return create_app(
        Settings(_env_file=None, upload_root=tmp_path / "runtime"),  # pyright: ignore[reportCallIssue]
        database=database,
        form_a5_provider=reader,
        drive_client=drive,
        vendor_name_finder=finder,
    )


@pytest.fixture
def first(application, session_for):
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client, name="Evaluator Satu")
        yield client


@pytest.fixture
def second(application, session_for):
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client, name="Evaluator Dua")
        yield client


def new_procurement(client, name="Perbaikan Dermaga Uji"):
    body = {**PROCUREMENT, "name": name}
    return client.post("/api/procurements", json=body).json()["id"]


@pytest.fixture
def procurement(first):
    return new_procurement(first)


def start(client, procurement_id, link=LINK, since=None):
    return client.post(
        f"/api/procurements/{procurement_id}/drive/checks",
        json={"link": link, "since_take_id": since},
    )


def wait(client, procurement_id, answer):
    for _ in range(500):
        if answer["status"] != "RUNNING":
            return answer
        time.sleep(0.01)
        answer = client.get(
            f"/api/procurements/{procurement_id}/drive/checks/{answer['check_id']}"
        ).json()
    raise AssertionError("check did not finish")


def listed(client, procurement_id, link=LINK, since=None):
    """The folder listed, waiting for the files to be chosen (or failed)."""
    response = start(client, procurement_id, link, since)
    assert response.status_code == 202, response.text
    return wait(client, procurement_id, response.json())


def start_reading(client, procurement_id, link=LINK, since=None, file_ids=None):
    """Lists the folder and starts reading the files chosen (by default those
    the choice starts with); answers the running check."""
    answer = listed(client, procurement_id, link, since)
    assert answer["status"] == "LISTED", answer
    if file_ids is None:
        file_ids = [item["id"] for item in answer["items"] if item["chosen"]]
    response = client.post(
        f"/api/procurements/{procurement_id}/drive/checks/{answer['check_id']}/read",
        json={"file_ids": file_ids},
    )
    assert response.status_code == 202, response.text
    return response.json()


def check(client, procurement_id, link=LINK, since=None):
    """Periksa folder with the files the choice starts with."""
    answer = listed(client, procurement_id, link, since)
    if answer["status"] != "LISTED":
        return answer
    return wait(
        client, procurement_id, start_reading_listed(client, procurement_id, answer)
    )


def start_reading_listed(client, procurement_id, answer):
    file_ids = [item["id"] for item in answer["items"] if item["chosen"]]
    response = client.post(
        f"/api/procurements/{procurement_id}/drive/checks/{answer['check_id']}/read",
        json={"file_ids": file_ids},
    )
    assert response.status_code == 202, response.text
    return response.json()


def by_name(answer):
    return {f["name"]: f for f in answer["files"]}


def take(client, check_id, oe=None):
    return client.post(
        "/api/drive/takes", json={"check_id": check_id, "oe_file_id": oe}
    )


def standard_folder(drive, reader):
    drive.file("folder-a", "f-oe", "OE-Perbaikan-Dermaga.xlsx", XLSX_MIME, book("RAB"))
    drive.file(
        "folder-a",
        "f-a5-karang",
        "Form-A5-Karang.pdf",
        PDF_MIME,
        reader.knows(a5("PT Karang Bahari Fiktif"), "PT Karang Bahari Fiktif"),
    )
    drive.file(
        "folder-a",
        "f-bid-karang",
        "Penawaran-Karang-Bahari-Fiktif.xlsx",
        XLSX_MIME,
        KARANG_BID,
    )


KARANG_BID = book(
    "Penawaran",
    rows=(
        "RINCIAN PENAWARAN HARGA",
        "PT PERTAMINA PATRA NIAGA",
        "PT. KARANG BAHARI FIKTIF",
    ),
)


# --- links and folder failures ------------------------------------------------


@pytest.mark.parametrize(
    ("link", "error"),
    [
        ("https://bit.ly/folder-pengadaan", "NOT_A_DRIVE_LINK"),
        ("ftp://drive.google.com/drive/folders/x", "NOT_A_DRIVE_LINK"),
        ("bukan link", "NOT_A_DRIVE_LINK"),
        ("https://drive.google.com/file/d/abc/view", "FILE_NOT_FOLDER"),
        ("https://drive.google.com/uc?id=abc&export=download", "FILE_NOT_FOLDER"),
        ("https://docs.google.com/spreadsheets/d/abc/edit", "FILE_NOT_FOLDER"),
        ("https://drive.google.com/drive/my-drive", "NO_FOLDER_IN_LINK"),
        ("https://drive.google.com/drive/folders/a'b", "FOLDER_NOT_ACCESSIBLE"),
    ],
)
def test_a_link_that_names_no_folder_is_refused_without_asking_drive(
    first, procurement, drive, link, error
):
    answer = start(first, procurement, link).json()
    assert answer == {"status": "FAILED", "error_code": error}
    assert drive.calls == []


def test_without_a_service_account_key_drive_is_never_called(
    database, tmp_path, session_for
):
    application = create_app(
        Settings(_env_file=None, upload_root=tmp_path / "runtime"),  # pyright: ignore[reportCallIssue]
        database=database,
    )
    assert application.state.drive_checks.client is None
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client)
        procurement_id = new_procurement(client)
        answer = start(client, procurement_id).json()
    assert answer == {"status": "FAILED", "error_code": "CHECK_INTERRUPTED"}


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("NOT_FOUND", "FOLDER_NOT_ACCESSIBLE"),
        ("FORBIDDEN", "FOLDER_NOT_ACCESSIBLE"),
        ("ADMIN_RESTRICTED", "ADMIN_RESTRICTED"),
        ("BUSY", "DRIVE_BUSY"),
        ("NETWORK", "CHECK_INTERRUPTED"),
        ("AUTH", "CHECK_INTERRUPTED"),
    ],
)
def test_drive_failures_on_the_folder_become_contract_codes(
    first, procurement, drive, kind, error
):
    drive.fail("get", "folder-a", kind)
    assert check(first, procurement) == {"status": "FAILED", "error_code": error}


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("NOT_FOUND", "CONTENT_NOT_LISTABLE"),
        ("FORBIDDEN", "CONTENT_NOT_LISTABLE"),
        ("BUSY", "DRIVE_BUSY"),
        ("NETWORK", "CHECK_INTERRUPTED"),
    ],
)
def test_drive_failures_while_listing_become_contract_codes(
    first, procurement, drive, kind, error
):
    drive.file("folder-a", "f1", "Catatan.xlsx", XLSX_MIME, book())
    drive.fail("list", "folder-a", kind)
    assert check(first, procurement) == {"status": "FAILED", "error_code": error}


def test_folder_states_drive_reports(first, procurement, drive):
    drive.file(None, "one-file", "OE.xlsx", XLSX_MIME, book())
    drive.folder("in-trash", trashed=True)
    drive.folder("closed", listable=False)
    drive.folder("empty")
    drive.folder("keyed", resource_key="kunci-1")
    drive.file("keyed", "k1", "Catatan.xlsx", XLSX_MIME, book())
    base = "https://drive.google.com"
    cases = {
        f"{base}/open?id=one-file": "FILE_NOT_FOLDER",
        f"{base}/drive/folders/in-trash": "FOLDER_TRASHED",
        f"{base}/drive/folders/closed": "CONTENT_NOT_LISTABLE",
        f"{base}/drive/folders/empty": "FOLDER_EMPTY",
        f"{base}/drive/folders/keyed": "FOLDER_NOT_ACCESSIBLE",
    }
    for link, error in cases.items():
        assert check(first, procurement, link) == {
            "status": "FAILED",
            "error_code": error,
        }, link
    # With its resource key, a link-shared folder opens.
    keyed = check(
        first, procurement, f"{base}/drive/u/1/folders/keyed?resourcekey=kunci-1"
    )
    assert keyed["status"] == "READY"


# --- a mixed folder ----------------------------------------------------------------


def test_a_mixed_folder_answers_every_file_with_its_candidates_and_problems(
    first, procurement, drive, reader
):
    standard_folder(drive, reader)
    lumut_a5 = reader.knows(a5("CV Lumut Samudra Fiktif"), "CV Lumut Samudra Fiktif")
    drive.file("folder-a", "f-a5-lumut", "Form A5 Lumut.pdf", PDF_MIME, lumut_a5)
    drive.file(
        "folder-a",
        "f-sheet-lumut",
        "Penawaran Lumut Samudra Fiktif",
        SHEET_MIME,
        book("Rekap", rows=("CV LUMUT SAMUDRA FIKTIF",)),
    )
    drive.file(
        "folder-a", "f-a5-unread", "Form-A5-Sungai-Lebar.pdf", PDF_MIME, a5(None)
    )
    drive.file(
        "folder-a", "f-bid-noname", "Penawaran.xlsx", XLSX_MIME, book(marker="x")
    )
    drive.file(
        "folder-a",
        "f-copy",
        "Penawaran-Karang-Bahari-Fiktif (1).xlsx",
        XLSX_MIME,
        KARANG_BID,
    )
    drive.file("folder-a", "f-hea", "Perhitungan HEA.xlsx", XLSX_MIME, book(marker="h"))
    drive.file("folder-a", "f-photo", "Foto lokasi.jpg", "image/jpeg", b"\xff\xd8")
    drive.file(
        "folder-a", "f-big", "Gambar teknis.pdf", PDF_MIME, size=25 * 1024 * 1024
    )
    drive.folder("f-sub", "Lampiran", parent="folder-a")
    drive.file("folder-a", "f-broken", "Pintasan Form A5", PDF_MIME, shortcut="gone")
    drive.file(None, "target", "Asli.pdf", PDF_MIME, a5("x"))
    drive.file("folder-a", "f-short", "Pintasan Penawaran", XLSX_MIME, shortcut="f-oe")
    drive.file(
        "folder-a",
        "f-locked",
        "Form-A5-Terkunci.pdf",
        PDF_MIME,
        a5("y"),
        can_download=False,
    )
    drive.file("folder-a", "f-denied", "Form-A5-Ditolak.pdf", PDF_MIME, a5("z"))
    drive.fail("download", "f-denied", "NOT_DOWNLOADABLE")
    drive.file(
        "folder-a", "f-broken-pdf", "Form-A5-Rusak.pdf", PDF_MIME, b"%PDF-1.7 rusak"
    )
    drive.file(
        "folder-a", "f-moving", "Penawaran-Bergerak.xlsx", XLSX_MIME, book(marker="m")
    )
    drive.changing.add("f-moving")
    drive.file("folder-a", "f-huge-sheet", "Penawaran Besar", SHEET_MIME, b"x")
    drive.fail("download", "f-huge-sheet", "TOO_LARGE")

    answer = check(first, procurement)

    assert answer["status"] == "READY"
    assert answer["folder"] == {
        "id": "folder-a",
        "name": "Perbaikan Dermaga Fiktif",
        "url": "https://drive.google.com/drive/folders/folder-a",
    }
    assert answer["used_by"] == []
    files = by_name(answer)
    oe = files["OE-Perbaikan-Dermaga.xlsx"]
    assert {k: oe[k] for k in ("format", "role", "vendor_name", "problem")} == {
        "format": "XLSX",
        "role": "OE",
        "vendor_name": None,
        "problem": None,
    }
    assert oe["sheets"] == ["RAB"] and oe["already_present"] is False
    assert oe["version"] == "1" and oe["byte_size"] == len(book("RAB"))
    assert oe["source_url"].startswith("/api/drive/files/")
    karang = files["Form-A5-Karang.pdf"]
    assert karang["role"] == "FORM_A5"
    assert karang["vendor_name"] == "PT Karang Bahari Fiktif"
    assert karang["form_a5"]["hpb"]["value"] == "1000"
    # The Rincian Penawaran prints the Vendor in its own spelling; the Form A5's wins.
    bid = files["Penawaran-Karang-Bahari-Fiktif.xlsx"]
    assert (bid["role"], bid["vendor_name"]) == (
        "VENDOR_BID",
        "PT Karang Bahari Fiktif",
    )
    sheet = files["Penawaran Lumut Samudra Fiktif"]
    assert sheet["format"] == "GOOGLE_SHEET" and sheet["sheets"] == ["Rekap"]
    assert sheet["vendor_name"] == "CV Lumut Samudra Fiktif"
    unread = files["Form-A5-Sungai-Lebar.pdf"]
    assert (unread["role"], unread["form_a5"], unread["problem"]) == (
        "FORM_A5",
        None,
        None,
    )
    # A file name is no Vendor: an unread Form A5 has none.
    assert unread["vendor_name"] is None
    assert files["Penawaran.xlsx"]["vendor_name"] is None
    problems = {name: f["problem"] for name, f in files.items()}
    assert problems | {} == {
        **problems,
        "Penawaran-Karang-Bahari-Fiktif (1).xlsx": "DUPLICATE",
        "Perhitungan HEA.xlsx": "NOT_INPUT",
        "Gambar teknis.pdf": "TOO_LARGE",
        "Pintasan Form A5": "BROKEN_SHORTCUT",
        "Form-A5-Terkunci.pdf": "NOT_DOWNLOADABLE",
        "Form-A5-Ditolak.pdf": "NOT_DOWNLOADABLE",
        "Form-A5-Rusak.pdf": "UNREADABLE",
        "Penawaran-Bergerak.xlsx": "CHANGED_WHILE_READING",
        "Penawaran Besar": "TOO_LARGE",
        "Pintasan Penawaran": "DUPLICATE",
    }
    # A subfolder and a picture are listed, never chosen, so never answered.
    assert "Lampiran" not in files and "Foto lokasi.jpg" not in files
    # Only usable files are kept and served; never a Google address.
    for f in answer["files"]:
        assert (f["source_url"] is not None) == (
            f["problem"] is None and f["role"] != "OTHER"
        )
        assert "google" not in (f["source_url"] or "")
    # Subfolders are never opened.
    assert ("list", "f-sub") not in drive.calls
    served = first.get(oe["source_url"])
    assert served.status_code == 200
    assert served.content == book("RAB")
    assert served.headers["content-type"] == XLSX_MIME
    assert served.headers["cache-control"] == "private, no-store"
    exported = first.get(sheet["source_url"])
    assert exported.content == book("Rekap", rows=("CV LUMUT SAMUDRA FIKTIF",))
    assert (
        "Penawaran%20Lumut%20Samudra%20Fiktif.xlsx"
        in exported.headers["content-disposition"]
    )


def test_an_xlsm_and_an_xls_in_the_folder_are_read_and_kept_as_they_are(
    first, procurement, drive, reader
):
    macro_oe = workbook(RAB, macro_sheet("Makro1"), macros=True)
    old_bid = make_xls(
        XlsSheet(
            "Penawaran",
            cells={
                (0, 1): "RINCIAN PENAWARAN HARGA",
                (2, 1): "PT. KARANG BAHARI FIKTIF",
            },
        ),
        XlsSheet("Grafik", kind=2),
        vba_project=True,
    )
    # Drive has written the macro workbook's type in lower case too.
    drive.file(
        "folder-a", "f-oe", "OE-Perbaikan-Dermaga.xlsm", XLSM_MIME.lower(), macro_oe
    )
    drive.file(
        "folder-a",
        "f-a5-karang",
        "Form-A5-Karang.pdf",
        PDF_MIME,
        reader.knows(a5("PT Karang Bahari Fiktif"), "PT Karang Bahari Fiktif"),
    )
    drive.file("folder-a", "f-bid", "Penawaran Karang", XLS_MIME, old_bid)

    files = by_name(check(first, procurement))

    oe, bid = files["OE-Perbaikan-Dermaga.xlsm"], files["Penawaran Karang"]
    assert [
        {k: f[k] for k in ("format", "role", "vendor_name", "problem", "sheets")}
        for f in (oe, bid)
    ] == [
        {
            "format": "XLSX",
            "role": "OE",
            "vendor_name": None,
            "problem": None,
            "sheets": ["RAB"],
        },
        {
            "format": "XLSX",
            "role": "VENDOR_BID",
            "vendor_name": "PT Karang Bahari Fiktif",
            "problem": None,
            "sheets": ["Penawaran"],
        },
    ]
    for f, content, content_type, name in (
        (oe, macro_oe, XLSM_MIME, "OE-Perbaikan-Dermaga.xlsm"),
        (bid, old_bid, XLS_MIME, "Penawaran%20Karang.xls"),
    ):
        served = first.get(f["source_url"])
        assert (served.content, served.headers["content-type"]) == (
            content,
            content_type,
        )
        assert name in served.headers["content-disposition"]


def bid_vendors(answer):
    return {
        f["name"]: f["vendor_name"]
        for f in answer["files"]
        if f["role"] == "VENDOR_BID"
    }


def test_a_rincian_penawaran_takes_the_vendor_of_the_form_a5_printed_in_it(
    first, procurement, drive, reader, finder
):
    drive.file(
        "folder-a",
        "f-a5-usaha",
        "Form A5 UJF.pdf",
        PDF_MIME,
        reader.knows(a5("PT. USAHA JAYA FIKTIF"), "PT. USAHA JAYA FIKTIF"),
    )
    # Named by initials only; the workbook prints the Vendor without the dot.
    drive.file(
        "folder-a",
        "f-bid-usaha",
        "Penawaran Harga UJF.xlsx",
        XLSX_MIME,
        book(
            rows=("Penawaran Harga", "PT PERTAMINA PATRA NIAGA", "PT USAHA JAYA FIKTIF")
        ),
    )

    answer = check(first, procurement)

    assert bid_vendors(answer) == {"Penawaran Harga UJF.xlsx": "PT. USAHA JAYA FIKTIF"}
    # Found in the cells: the workbook is never sent out.
    assert finder.calls == []


def test_without_its_form_a5_the_vendor_is_read_fifty_lines_at_a_time(
    first, procurement, drive, finder
):
    lines = [f"Item {n}" for n in range(1, 71)] + ["Penyedia: PT Baru Fiktif"]
    lines += [f"Item {n}" for n in range(71, 200)]
    # Empty rows are no lines.
    drive.file(
        "folder-a", "f-bid", "Penawaran.xlsx", XLSX_MIME, book(rows=("", *lines))
    )

    answer = check(first, procurement)

    assert bid_vendors(answer) == {"Penawaran.xlsx": "PT Baru Fiktif"}
    # The name is on line 71: the second piece finds it and reading stops.
    assert [len(piece) for piece in finder.calls] == [50, 50]
    assert finder.calls[0][0] == "Item 1"


def test_a_vendor_read_from_the_workbook_lands_on_its_form_a5(
    first, procurement, drive, reader, finder
):
    drive.file(
        "folder-a",
        "f-a5",
        "Form A5.pdf",
        PDF_MIME,
        reader.knows(a5("CV Baru Fiktif"), "CV Baru Fiktif"),
    )
    # The cell names the Vendor in a sentence, so only the reader finds it.
    drive.file(
        "folder-a",
        "f-bid",
        "Penawaran.xlsx",
        XLSX_MIME,
        book(rows=("Hormat kami, CV Baru Fiktif", "Penyedia: CV. BARU FIKTIF")),
    )

    answer = check(first, procurement)

    assert bid_vendors(answer) == {"Penawaran.xlsx": "CV Baru Fiktif"}
    assert len(finder.calls) == 1


def test_a_workbook_printing_two_vendors_of_the_folder_is_read_by_the_reader(
    first, procurement, drive, reader, finder
):
    for name in ("PT Satu Fiktif", "PT Dua Fiktif"):
        drive.file(
            "folder-a",
            f"f-{name}",
            f"Form A5 {name}.pdf",
            PDF_MIME,
            reader.knows(a5(name), name),
        )
    drive.file(
        "folder-a",
        "f-bid",
        "Penawaran.xlsx",
        XLSX_MIME,
        book(rows=("PT Satu Fiktif", "PT Dua Fiktif", "Penyedia: PT Dua Fiktif")),
    )

    answer = check(first, procurement)

    assert bid_vendors(answer) == {"Penawaran.xlsx": "PT Dua Fiktif"}
    assert len(finder.calls) == 1


def test_a_vendor_not_found_in_four_pieces_stays_unknown(
    first, procurement, drive, finder
):
    lines = tuple(f"Item {n}" for n in range(1, 301))
    drive.file(
        "folder-a",
        "f-bid",
        "Penawaran PT Nama Berkas.xlsx",
        XLSX_MIME,
        book(rows=lines),
    )

    answer = check(first, procurement)

    # Never the file name: the preview lists it under "Vendor belum diketahui".
    assert bid_vendors(answer) == {"Penawaran PT Nama Berkas.xlsx": None}
    assert [len(piece) for piece in finder.calls] == [50, 50, 50, 50]


def test_another_akun_sees_the_same_check(first, second, procurement, drive, reader):
    standard_folder(drive, reader)
    answer = check(first, procurement)
    again = second.get(
        f"/api/procurements/{procurement}/drive/checks/{answer['check_id']}"
    )
    assert again.json() == answer


# --- progress, Batal and restarts --------------------------------------------------


def test_a_check_reports_its_progress_and_batal_stops_it(
    first, procurement, drive, reader, application
):
    standard_folder(drive, reader)
    gate = asyncio.Event()
    drive.gate = gate
    started = start_reading(first, procurement)
    assert started["status"] == "RUNNING"
    path = f"/api/procurements/{procurement}/drive/checks/{started['check_id']}"
    for _ in range(300):
        progress = first.get(path).json()
        files = progress["progress"].get("files", [])
        if files and all(file["state"] == "READING" for file in files):
            break
        time.sleep(0.01)
    # Each file is being downloaded: the first step under way.
    assert progress == {
        "status": "RUNNING",
        "check_id": started["check_id"],
        "progress": {
            "read": 0,
            "total": 3,
            "files": [
                {"id": file_id, "name": name, "state": "READING", "step": None}
                for file_id, name in (
                    ("f-oe", "OE-Perbaikan-Dermaga.xlsx"),
                    ("f-a5-karang", "Form-A5-Karang.pdf"),
                    ("f-bid-karang", "Penawaran-Karang-Bahari-Fiktif.xlsx"),
                )
            ],
        },
    }
    assert first.delete(path).status_code == 204
    assert first.get(path).json() == {
        "status": "FAILED",
        "error_code": "CHECK_INTERRUPTED",
    }
    # Nothing of a stopped check can be taken.
    assert code(take(first, started["check_id"])) == "DRIVE_CHECK_NOT_READY"


def test_a_check_whose_process_died_reads_as_interrupted(
    first, procurement, application, database
):
    from datetime import UTC, datetime, timedelta

    from app.modules.drive.infrastructure.tables import DriveCheckRow

    with database.transaction() as db:
        row = DriveCheckRow(
            procurement_id=procurement,
            link=LINK,
            status="RUNNING",
            read_count=1,
            total_count=4,
            created_by_account_id=db.execute(
                __import__("sqlalchemy").text("SELECT id FROM accounts LIMIT 1")
            ).scalar_one(),
            created_by_name="Evaluator Satu",
            heartbeat_at=datetime.now(UTC) - timedelta(minutes=6),
        )
        db.add(row)
        db.flush()
        check_id = row.id
    answer = first.get(f"/api/procurements/{procurement}/drive/checks/{check_id}")
    assert answer.json() == {"status": "FAILED", "error_code": "CHECK_INTERRUPTED"}


def test_an_unknown_check_is_not_found(first, procurement):
    other = "00000000-0000-4000-8000-000000000000"
    response = first.get(f"/api/procurements/{procurement}/drive/checks/{other}")
    assert (response.status_code, code(response)) == (404, "DRIVE_CHECK_NOT_FOUND")


# --- Ambil berkas, batches and Periksa lagi ----------------------------------------


def overview(client):
    return client.get("/api/drive").json()


def test_taking_keeps_exactly_the_files_the_preview_takes(
    first, second, procurement, drive, reader
):
    standard_folder(drive, reader)
    drive.file("folder-a", "f-oe-2", "OE Lama.xlsx", XLSX_MIME, book("Lama"))
    drive.file("folder-a", "f-unknown", "Penawaran.xlsx", XLSX_MIME, book(marker="u"))
    drive.file("folder-a", "f-hea", "Perhitungan HEA.xlsx", XLSX_MIME, book(marker="h"))
    answer = check(first, procurement)

    taken = take(first, answer["check_id"], oe="f-oe-2")
    assert taken.status_code == 201, taken.text
    batch_id = taken.json()["batch_id"]

    seen = overview(second)
    (batch,) = seen["batches"]
    assert batch["id"] == batch_id and batch["procurement_id"] == procurement
    assert [(i["file"]["id"], i["vendor"], i["status"]) for i in batch["items"]] == [
        ("f-oe-2", None, "READY"),
        ("f-a5-karang", "PT Karang Bahari Fiktif", "READY"),
        ("f-bid-karang", "PT Karang Bahari Fiktif", "READY"),
    ]
    assert batch["items"][0]["file"]["source_url"].startswith("/api/drive/files/")
    assert batch["items"][0]["sha256"] == hashlib.sha256(book("Lama")).hexdigest()
    (link,) = seen["links"]
    assert link["procurement_id"] == procurement and link["link"] == LINK
    assert link["folder"]["id"] == "folder-a"
    assert link["last_take"]["id"] == batch_id
    assert sorted(link["taken"]) == ["f-a5-karang", "f-bid-karang", "f-oe-2"]
    # One pengambilan per check.
    assert code(take(first, answer["check_id"])) == "DRIVE_CHECK_TAKEN"


def test_taking_is_refused_while_a_batch_is_open_or_with_nothing_to_take(
    first, procurement, drive, reader
):
    drive.file("folder-a", "f-hea", "Perhitungan HEA.xlsx", XLSX_MIME, book(marker="h"))
    nothing = check(first, procurement)
    assert code(take(first, nothing["check_id"])) == "NOTHING_TO_TAKE"
    assert overview(first) == {"links": [], "batches": []}

    standard_folder(drive, reader)
    one = check(first, procurement)
    assert take(first, one["check_id"]).status_code == 201
    two = check(first, procurement)
    response = take(first, two["check_id"])
    assert (response.status_code, code(response)) == (409, "DRIVE_BATCH_OPEN")
    assert len(overview(first)["batches"]) == 1


def test_a_folder_used_by_another_pengadaan_is_reported(
    first, procurement, drive, reader
):
    standard_folder(drive, reader)
    taken = check(first, procurement)
    take(first, taken["check_id"])
    other = new_procurement(first, "Pengadaan Lain Uji")
    answer = check(first, other)
    assert answer["used_by"] == [
        {"procurement_id": procurement, "name": "Perbaikan Dermaga Uji"}
    ]


def save_form_a5(client, procurement_id, vendor_name, content):
    vendor = client.post(
        f"/api/procurements/{procurement_id}/vendors", json={"name": vendor_name}
    ).json()
    document = post_pdf(
        client,
        f"/api/procurements/{procurement_id}/documents",
        content,
        filename="Form-A5.pdf",
        params={"role": "FORM_A5", "vendor_id": vendor["id"]},
    ).json()
    path = f"/api/procurements/{procurement_id}/documents/{document['id']}/review"
    saved = client.put(
        path,
        json={
            "expected_revision": 1,
            "values": {
                "hpb": "1000",
                "hpj": "2000",
                "knb": "50",
                "tkdn_barang": "0.4",
                "tkdn_jasa": "0.6",
            },
        },
    ).json()
    review = saved["review"]
    confirmed = client.post(
        path + "/confirmation",
        json={
            "expected_revision": review["revision"],
            "verified_issue_ids": [w["id"] for w in review["warnings"]],
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    return vendor["id"], document


def save_sheet(client, procurement_id, file, role="OE", vendor_id=None, sha=None):
    content = client.get(file["source_url"]).content
    body = {
        "role": role,
        "filename": file["name"],
        "drive_file": {
            "id": file["source_url"].split("/")[-2],
            "sha256": sha or hashlib.sha256(content).hexdigest(),
        },
        "sheet": SHEET,
        **({"vendor_id": vendor_id} if vendor_id else {}),
    }
    return client.post(f"/api/procurements/{procurement_id}/spreadsheets", json=body)


def confirm_sheet(client, document):
    return client.post(
        f"/api/procurements/{document['procurement_id']}/documents/{document['id']}"
        "/spreadsheet/confirmation",
        # The invented table has one figure that needs typing.
        json={"expected_revision": 1, "edits": [FIX], "acknowledged": True},
    )


def test_documents_saved_from_a_batch_finish_it_and_stay_after_a_restart(
    first, procurement, drive, reader, database, tmp_path, session_for
):
    standard_folder(drive, reader)
    answer = check(first, procurement)
    batch_id = take(first, answer["check_id"]).json()["batch_id"]
    files = by_name(answer)

    # The OE through the stored Drive file, without sending its bytes again.
    oe = save_sheet(first, procurement, files["OE-Perbaikan-Dermaga.xlsx"])
    assert oe.status_code == 201, oe.text
    assert oe.json()["sha256"] == hashlib.sha256(book("RAB")).hexdigest()
    items = overview(first)["batches"][0]["items"]
    assert items[0]["status"] == "READY"
    assert items[0]["document"] == {"id": oe.json()["id"], "revision": 1}
    assert confirm_sheet(first, oe.json()).status_code == 200

    # The Form A5 through the usual upload of its bytes.
    pdf = first.get(files["Form-A5-Karang.pdf"]["source_url"]).content
    vendor_id, _ = save_form_a5(first, procurement, "PT Karang Bahari Fiktif", pdf)
    bid = save_sheet(
        first,
        procurement,
        files["Penawaran-Karang-Bahari-Fiktif.xlsx"],
        role="VENDOR_BID",
        vendor_id=vendor_id,
    )
    assert bid.status_code == 201, bid.text
    assert confirm_sheet(first, bid.json()).status_code == 200

    # A new server process reads the same batch, now finished.
    restarted = create_app(
        Settings(_env_file=None, upload_root=tmp_path / "runtime"),  # pyright: ignore[reportCallIssue]
        database=database,
        form_a5_provider=reader,
        drive_client=drive,
    )
    with TestClient(restarted, base_url=HTTPS) as client:
        session_for(client)
        (batch,) = overview(client)["batches"]
        assert batch["id"] == batch_id
        assert [i["status"] for i in batch["items"]] == ["DONE", "DONE", "DONE"]
        # A finished batch lets the next pengambilan through.
        drive.file(
            "folder-a",
            "f-new",
            "Form-A5-Baru.pdf",
            PDF_MIME,
            reader.knows(a5("PT Baru Fiktif"), "PT Baru Fiktif"),
        )
        again = check(client, procurement)
        files = by_name(again)
        assert files["OE-Perbaikan-Dermaga.xlsx"]["already_present"] is True
        assert files["Form-A5-Karang.pdf"]["already_present"] is True
        assert files["Penawaran-Karang-Bahari-Fiktif.xlsx"]["already_present"] is True
        assert files["Form-A5-Baru.pdf"]["already_present"] is False
        assert take(client, again["check_id"]).status_code == 201


def test_a_discarded_upload_leaves_its_batch_file_waiting_again(
    first, procurement, drive, reader
):
    standard_folder(drive, reader)
    answer = check(first, procurement)
    take(first, answer["check_id"])
    file = by_name(answer)["OE-Perbaikan-Dermaga.xlsx"]
    oe = save_sheet(first, procurement, file).json()

    discarded = first.post(
        f"/api/procurements/{procurement}/documents/{oe['id']}/discard",
        params={"expected_revision": 1},
    )
    assert discarded.status_code == 204, discarded.text
    item = overview(first)["batches"][0]["items"][0]
    assert item.get("document") is None
    # The same batch file can be saved again.
    assert save_sheet(first, procurement, file).status_code == 201


def test_a_drive_file_upload_needs_the_bytes_the_browser_read(
    first, procurement, drive, reader
):
    standard_folder(drive, reader)
    answer = check(first, procurement)
    file = by_name(answer)["OE-Perbaikan-Dermaga.xlsx"]
    wrong = save_sheet(first, procurement, file, sha="0" * 64)
    assert (wrong.status_code, code(wrong)) == (409, "DRIVE_FILE_MISMATCH")
    other = new_procurement(first, "Pengadaan Lain")
    elsewhere = save_sheet(first, other, file)
    assert code(elsewhere) == "DRIVE_FILE_MISMATCH"
    both = first.post(
        f"/api/procurements/{procurement}/spreadsheets",
        json={
            "role": "OE",
            "filename": "OE.xlsx",
            "stored_file": {
                "id": "00000000-0000-4000-8000-000000000001",
                "sha256": "0" * 64,
            },
            "drive_file": {"id": file["source_url"].split("/")[-2], "sha256": "0" * 64},
            "sheet": SHEET,
        },
    )
    assert code(both) == "INVALID_SHEET"


def test_skipping_a_form_a5_skips_it_and_its_rincian_penawaran(
    first, second, procurement, drive, reader
):
    standard_folder(drive, reader)
    answer = check(first, procurement)
    batch_id = take(first, answer["check_id"]).json()["batch_id"]
    skip = f"/api/drive/batches/{batch_id}/items/f-a5-karang/skip"
    assert first.post(skip).status_code == 204
    assert first.post(skip).status_code == 204
    statuses = [i["status"] for i in overview(second)["batches"][0]["items"]]
    assert statuses == ["READY", "SKIPPED", "READY"]
    # Only the OE is left; finishing it closes the batch.
    oe = save_sheet(first, procurement, by_name(answer)["OE-Perbaikan-Dermaga.xlsx"])
    confirm_sheet(first, oe.json())
    later = check(first, procurement)
    response = take(first, later["check_id"])
    assert response.status_code == 201, response.text


def test_buang_semua_skips_an_oe_and_a_rincian_penawaran_too(
    first, second, procurement, drive, reader
):
    standard_folder(drive, reader)
    answer = check(first, procurement)
    batch_id = take(first, answer["check_id"]).json()["batch_id"]
    for file_id in ("f-oe", "f-bid-karang", "f-a5-karang"):
        skip = f"/api/drive/batches/{batch_id}/items/{file_id}/skip"
        assert first.post(skip).status_code == 204
    statuses = [i["status"] for i in overview(second)["batches"][0]["items"]]
    assert statuses == ["SKIPPED", "SKIPPED", "SKIPPED"]
    # Nothing is left, so the batch is closed and the folder can be taken again.
    later = check(first, procurement)
    assert take(first, later["check_id"]).status_code == 201


def test_periksa_lagi_reads_only_new_or_changed_files(
    first, procurement, drive, reader
):
    standard_folder(drive, reader)
    answer = check(first, procurement)
    batch_id = take(first, answer["check_id"]).json()["batch_id"]
    for item_id in ("f-a5-karang",):
        first.post(f"/api/drive/batches/{batch_id}/items/{item_id}/skip")
    oe = save_sheet(first, procurement, by_name(answer)["OE-Perbaikan-Dermaga.xlsx"])
    confirm_sheet(first, oe.json())

    drive.change("f-bid-karang", book("Penawaran", marker="karang-2"))
    drive.file(
        "folder-a",
        "f-a5-lumut",
        "Form-A5-Lumut.pdf",
        PDF_MIME,
        reader.knows(a5("CV Lumut Samudra Fiktif"), "CV Lumut Samudra Fiktif"),
    )
    downloads_before = [c for c in drive.calls if c[0] == "download"]
    again = check(first, procurement, since=batch_id)
    assert again["status"] == "READY"
    assert sorted((f["id"], f["change"], f["version"]) for f in again["files"]) == [
        ("f-a5-lumut", "NEW", "1"),
        ("f-bid-karang", "CHANGED", "2"),
    ]
    downloads = [c for c in drive.calls if c[0] == "download"][len(downloads_before) :]
    assert sorted(c[1] for c in downloads) == ["f-a5-lumut", "f-bid-karang"]
    # Nothing new since then: nothing starts chosen, not an empty folder.
    taken = take(first, again["check_id"]).json()["batch_id"]
    for item in overview(first)["batches"][-1]["items"]:
        if item["file"]["role"] == "FORM_A5":
            first.post(f"/api/drive/batches/{taken}/items/{item['file']['id']}/skip")
    quiet = listed(first, procurement, since=taken)
    assert quiet["status"] == "LISTED"
    assert [item for item in quiet["items"] if item["chosen"]] == []


def test_ganti_link_forgets_the_folder_of_the_pengadaan(
    first, procurement, drive, reader
):
    standard_folder(drive, reader)
    take(first, check(first, procurement)["check_id"])
    assert len(overview(first)["links"]) == 1
    assert (
        first.delete(f"/api/procurements/{procurement}/drive/link").status_code == 204
    )
    assert overview(first)["links"] == []
    assert len(overview(first)["batches"]) == 1


def test_drive_routes_need_a_session(application, procurement):
    with TestClient(application, base_url=HTTPS) as client:
        assert client.get("/api/drive").status_code == 401
        assert start(client, procurement).status_code == 401


def test_periksa_lagi_sees_a_new_version_behind_a_shortcut(
    first, procurement, drive, reader
):
    standard_folder(drive, reader)
    drive.file(None, "elsewhere", "Penawaran-Lumut.xlsx", XLSX_MIME, book(marker="lm"))
    drive.file(
        "folder-a",
        "f-short",
        "Penawaran Lumut Samudra",
        XLSX_MIME,
        shortcut="elsewhere",
    )
    answer = check(first, procurement)
    batch_id = take(first, answer["check_id"]).json()["batch_id"]
    quiet = listed(first, procurement, since=batch_id)
    assert [item for item in quiet["items"] if item["chosen"]] == []
    drive.change("elsewhere", book(marker="lm-2"))
    again = check(first, procurement, since=batch_id)
    assert [(f["id"], f["change"], f["version"]) for f in again["files"]] == [
        ("f-short", "CHANGED", "2")
    ]


# --- reading several files at once -------------------------------------------


class CrowdReader(NamedReader):
    """Counts how many Form A5 are being read at the same moment; a reading
    waits until `crowd` of them are underway, and fails if that never comes."""

    def __init__(self, crowd: int):
        super().__init__()
        self.crowd = crowd
        self.reading = 0
        self.most = 0
        self._together = asyncio.Event()

    async def extract(self, content: bytes) -> ProviderOutput:
        self.reading += 1
        self.most = max(self.most, self.reading)
        if self.reading >= self.crowd:
            self._together.set()
        try:
            await asyncio.wait_for(self._together.wait(), timeout=2)
        except TimeoutError:
            raise ExtractionFailed("UNSUPPORTED_LAYOUT") from None
        else:
            await asyncio.sleep(0.05)
            return await super().extract(content)
        finally:
            self.reading -= 1


def crowd_folder(drive, reader, count):
    for number in range(1, count + 1):
        vendor = f"PT Vendor Fiktif {number}"
        drive.file(
            "folder-a",
            f"f-a5-{number}",
            f"Form-A5-Vendor-{number}.pdf",
            PDF_MIME,
            reader.knows(a5(vendor), vendor),
        )


@pytest.mark.parametrize("reader", [CrowdReader(crowd=2)])
def test_a_check_reads_several_form_a5_at_once(first, procurement, drive, reader):
    crowd_folder(drive, reader, 2)
    answer = check(first, procurement)
    assert answer["status"] == "READY", answer
    files = by_name(answer)
    assert files["Form-A5-Vendor-1.pdf"]["vendor_name"] == "PT Vendor Fiktif 1"
    assert files["Form-A5-Vendor-2.pdf"]["vendor_name"] == "PT Vendor Fiktif 2"


@pytest.mark.parametrize("reader", [CrowdReader(crowd=4)])
def test_a_check_reads_at_most_four_files_at_once(first, procurement, drive, reader):
    crowd_folder(drive, reader, 6)
    answer = check(first, procurement)
    assert answer["status"] == "READY", answer
    assert reader.most == 4
    assert [f["vendor_name"] for f in answer["files"]] == [
        f"PT Vendor Fiktif {number}" for number in range(1, 7)
    ]
