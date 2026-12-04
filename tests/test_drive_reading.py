# ruff: noqa: F811  (the fixtures imported from test_drive)
"""A Folder Pengadaan whose workbooks the server's reader reads during the
check (data-contracts §19.1, §22): the reader, not the file name, says which
file is the OE and which a Rincian Penawaran, and the review opens the kept
reading. An in-memory Drive and a fake AI; every file and name is invented and
nothing leaves the machine."""

import asyncio
import copy
import hashlib
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.modules.drive.contracts import (
    PDF_MIME,
    SHEET_MIME,
    XLS_MIME,
    XLSM_MIME,
    XLSX_MIME,
)
from app.modules.drive.domain.workbook import rows as workbook_rows
from app.modules.extraction.contracts import ExtractionFailed
from app.modules.extraction.structured import StructuredReply, Usage
from tests.drive_fake import FakeDrive
from tests.linked_workbook import linked_workbook
from tests.test_drive import (  # noqa: F401  (fixtures)
    LineFinder,
    NamedReader,
    a5,
    by_name,
    check,
    new_procurement,
    overview,
    start_reading,
    take,
)
from tests.test_spreadsheet_reading import (
    ANSWER,
    RAB,
    RAB_XLS,
    macro_sheet,
    row,
    sheet,
    workbook,
)
from tests.test_spreadsheet_reading import text as cell
from tests.test_stored_documents import HTTPS, code
from tests.xls_builder import XlsSheet, make_xls


class FolderAI:
    """Answers each workbook by the name the check sent with it: the kind the
    test gave that name, or its failure. Records the names it was asked."""

    name = "fake"
    model = "fake-structure-1"

    def __init__(self, kinds: dict[str, str | Exception]):
        self.kinds = kinds
        self.asked: list[str] = []
        # When set, every answer waits until it is set (from the test thread).
        self.gate: threading.Event | None = None
        self.reading = 0
        self.most = 0

    async def generate(self, request):
        filename = json.loads(request.content)["file"]
        self.asked.append(filename)
        self.reading += 1
        self.most = max(self.most, self.reading)
        try:
            while self.gate is not None and not self.gate.is_set():
                await asyncio.sleep(0.01)
        finally:
            self.reading -= 1
        kind = self.kinds[filename]
        if isinstance(kind, Exception):
            raise kind
        return StructuredReply(
            data={**copy.deepcopy(ANSWER), "document_kind": kind},
            usage=Usage(self.model, 1200, 340, 56),
        )


def detail_book(note: str) -> bytes:
    """The RAB table the fake answers, with a note sheet that makes the file
    its own (and may name a Vendor)."""
    return workbook(RAB, sheet("Catatan", row(1, cell("A1", note))))


DATA_1 = detail_book("Data satu")
KARANG = detail_book("PT. KARANG BAHARI FIKTIF")
LUMUT = detail_book("CV LUMUT SAMUDRA FIKTIF")
NOT_A_TABLE = detail_book("Daftar hadir")
UNREAD = detail_book("Data dua")
UNREAD_KARANG = detail_book("PT Karang Bahari Fiktif")

FAILED = ExtractionFailed("PROVIDER_UNAVAILABLE")


@pytest.fixture
def ai():
    return FolderAI({})


@pytest.fixture
def allowed():
    return True


@pytest.fixture
def drive():
    fake = FakeDrive()
    fake.folder("folder-a", "Perbaikan Dermaga Fiktif")
    return fake


@pytest.fixture
def reader():
    return NamedReader()


@pytest.fixture
def first(database, tmp_path, drive, reader, ai, allowed, session_for):
    application = create_app(
        Settings(  # pyright: ignore[reportCallIssue]
            _env_file=None,
            upload_root=tmp_path / "runtime",
            extraction_external_allowed=allowed,
        ),
        database=database,
        form_a5_provider=reader,
        drive_client=drive,
        vendor_name_finder=LineFinder(),
        spreadsheet_client=ai,
    )
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client, name="Evaluator Satu")
        yield client


@pytest.fixture
def procurement(first):
    return new_procurement(first)


def karang_a5(drive, reader):
    drive.file(
        "folder-a",
        "f-a5-karang",
        "Form-A5-Karang.pdf",
        PDF_MIME,
        reader.knows(a5("PT Karang Bahari Fiktif"), "PT Karang Bahari Fiktif"),
    )


def open_reading(client, file, content: bytes, role="OE", sha=None):
    """The review opening a checked file: the reading of the bytes PRISM keeps."""
    return client.post(
        "/api/spreadsheet-readings",
        json={
            "filename": file["name"],
            "drive_file": {
                "id": file["source_url"].split("/")[-2],
                "sha256": sha or hashlib.sha256(content).hexdigest(),
            },
            "role": role,
        },
    )


def summary(file):
    keys = ("role", "vendor_name", "problem", "not_read")
    return {key: file.get(key) for key in keys}


def test_workbooks_named_anything_are_known_by_what_the_reader_finds(
    first, procurement, drive, reader, ai
):
    karang_a5(drive, reader)
    drive.file("folder-a", "f-data", "Data 1.xlsx", XLSX_MIME, DATA_1)
    drive.file("folder-a", "f-sheet", "Lampiran B", SHEET_MIME, KARANG)
    # The name says OE, the reader finds a Rincian Penawaran.
    drive.file("folder-a", "f-named", "OE Lumut.xlsx", XLSX_MIME, LUMUT)
    drive.file("folder-a", "f-list", "Penawaran Lama.xlsx", XLSX_MIME, NOT_A_TABLE)
    ai.kinds.update(
        {
            "Data 1.xlsx": "OE",
            "Lampiran B.xlsx": "VENDOR_BID",
            "OE Lumut.xlsx": "VENDOR_BID",
            "Penawaran Lama.xlsx": "NOT_INPUT",
        }
    )

    answer = check(first, procurement)

    assert answer["status"] == "READY", answer
    files = by_name(answer)
    assert summary(files["Data 1.xlsx"]) == {
        "role": "OE",
        "vendor_name": None,
        "problem": None,
        "not_read": None,
    }
    assert summary(files["Lampiran B"]) == {
        "role": "VENDOR_BID",
        "vendor_name": "PT Karang Bahari Fiktif",
        "problem": None,
        "not_read": None,
    }
    assert summary(files["OE Lumut.xlsx"])["role"] == "VENDOR_BID"
    assert summary(files["Penawaran Lama.xlsx"]) == {
        "role": "OTHER",
        "vendor_name": None,
        "problem": "NOT_INPUT",
        "not_read": None,
    }
    # Form A5 is read as before; only the workbooks went to the reader.
    assert files["Form-A5-Karang.pdf"]["role"] == "FORM_A5"
    assert sorted(ai.asked) == [
        "Data 1.xlsx",
        "Lampiran B.xlsx",
        "OE Lumut.xlsx",
        "Penawaran Lama.xlsx",
    ]
    assert take(first, answer["check_id"]).status_code == 201


def test_progress_counts_a_workbook_once_the_reader_has_read_it(
    first, procurement, drive, reader, ai
):
    karang_a5(drive, reader)
    drive.file("folder-a", "f-data", "Data 1.xlsx", XLSX_MIME, DATA_1)
    ai.kinds["Data 1.xlsx"] = "OE"
    ai.gate = threading.Event()
    started = start_reading(first, procurement)
    path = f"/api/procurements/{procurement}/drive/checks/{started['check_id']}"

    def counted(progress):
        return {key: progress[key] for key in ("read", "total")}

    try:
        for _ in range(300):
            progress = first.get(path).json()
            if progress["progress"]["read"] == 1 and ai.asked:
                break
            time.sleep(0.01)
        assert counted(progress["progress"]) == {"read": 1, "total": 2}
        time.sleep(0.3)
        # Downloaded and validated, yet not counted while the reader reads it.
        later = first.get(path).json()["progress"]
        assert counted(later) == {"read": 1, "total": 2}
        # Each file says where it is: the Form A5 is done, the workbook read.
        assert [
            {k: f.get(k) for k in ("name", "state", "step", "done", "parts", "role")}
            for f in later["files"]
        ] == [
            {
                "name": "Form-A5-Karang.pdf",
                "state": "DONE",
                "step": None,
                "done": None,
                "parts": None,
                "role": "FORM_A5",
            },
            {
                "name": "Data 1.xlsx",
                "state": "READING",
                "step": "OPEN",
                "done": 0,
                "parts": 1,
                "role": None,
            },
        ]
    finally:
        ai.gate.set()
    for _ in range(300):
        answer = first.get(path).json()
        if answer["status"] != "RUNNING":
            break
        time.sleep(0.01)
    assert answer["status"] == "READY"
    assert by_name(answer)["Data 1.xlsx"]["role"] == "OE"


def test_a_check_reads_at_most_four_workbooks_at_once(first, procurement, drive, ai):
    for number in range(1, 7):
        name = f"Data {number}.xlsx"
        drive.file("folder-a", f"f-{number}", name, XLSX_MIME, detail_book(name))
        ai.kinds[name] = "VENDOR_BID"
    ai.gate = threading.Event()
    started = start_reading(first, procurement)
    path = f"/api/procurements/{procurement}/drive/checks/{started['check_id']}"
    try:
        for _ in range(500):
            if ai.reading == 4:
                break
            time.sleep(0.01)
        time.sleep(0.2)
        # The other two wait for a reading to end.
        assert (ai.reading, len(ai.asked)) == (4, 4)
    finally:
        ai.gate.set()
    for _ in range(500):
        answer = first.get(path).json()
        if answer["status"] != "RUNNING":
            break
        time.sleep(0.01)
    assert answer["status"] == "READY", answer
    assert (len(ai.asked), ai.most) == (6, 4)


def test_the_review_opens_the_reading_of_the_check_without_reading_again(
    first, procurement, drive, ai
):
    drive.file("folder-a", "f-data", "Data 1.xlsx", XLSX_MIME, DATA_1)
    drive.file("folder-a", "f-sheet", "Lampiran B", SHEET_MIME, KARANG)
    ai.kinds.update({"Data 1.xlsx": "OE", "Lampiran B.xlsx": "VENDOR_BID"})
    answer = check(first, procurement)
    files = by_name(answer)

    opened = open_reading(first, files["Data 1.xlsx"], DATA_1)

    assert opened.status_code == 200, opened.text
    reading = opened.json()
    assert reading["document_kind"] == "OE" and reading["sheet_id"] == "RAB"
    assert [s["id"] for s in reading["sheets"]] == ["RAB"]
    assert reading["sheets"][0]["warnings"] == []
    # A Google Sheet is read under its exported name, with the labels of a
    # wrong place as for an upload.
    bid = open_reading(first, files["Lampiran B"], KARANG, role="OE").json()
    assert bid["sheets"][0]["warnings"][0] == (
        "Berkas ini tampak seperti Rincian Penawaran, bukan OE."
    )
    assert sorted(ai.asked) == ["Data 1.xlsx", "Lampiran B.xlsx"]


def test_an_xls_and_an_xlsm_are_read_in_the_check_and_opened_without_reading_again(
    first, procurement, drive, ai
):
    old = make_xls(RAB_XLS, XlsSheet("Grafik", kind=2), vba_project=True)
    macro = workbook(RAB, macro_sheet("Makro1"), macros=True)
    drive.file("folder-a", "f-old", "Data Lama.xls", XLS_MIME, old)
    drive.file("folder-a", "f-macro", "Data Makro.xlsm", XLSM_MIME, macro)
    ai.kinds.update({"Data Lama.xls": "OE", "Data Makro.xlsm": "VENDOR_BID"})

    files = by_name(check(first, procurement))

    assert [files[n]["role"] for n in ("Data Lama.xls", "Data Makro.xlsm")] == [
        "OE",
        "VENDOR_BID",
    ]
    for name, content in (("Data Lama.xls", old), ("Data Makro.xlsm", macro)):
        opened = open_reading(first, files[name], content)
        assert opened.status_code == 200, opened.text
        assert opened.json()["sheet_id"] == "RAB"
    assert sorted(ai.asked) == ["Data Lama.xls", "Data Makro.xlsm"]


MIB = 1024 * 1024


def test_a_50_mib_workbook_large_for_its_link_caches_is_read_in_the_check(
    first, procurement, drive, ai
):
    big = linked_workbook(DATA_1, 50 * MIB)
    drive.file("folder-a", "f-big", "OE Besar.xlsx", XLSX_MIME, big)
    # A Google Sheet's size is known only once it is exported. Other bytes, or
    # the kept reading of the first file would answer for it.
    sheet = linked_workbook(DATA_1, 50 * MIB - 1)
    drive.file("folder-a", "f-sheet", "Rekap Besar", SHEET_MIME, sheet)
    ai.kinds.update({"OE Besar.xlsx": "OE", "Rekap Besar.xlsx": "NOT_INPUT"})

    files = by_name(check(first, procurement))

    assert summary(files["OE Besar.xlsx"]) == {
        "role": "OE",
        "vendor_name": None,
        "problem": None,
        "not_read": None,
    }
    assert files["OE Besar.xlsx"]["byte_size"] == 50 * MIB
    assert files["Rekap Besar"]["problem"] == "NOT_INPUT"
    opened = open_reading(first, files["OE Besar.xlsx"], big)
    assert opened.status_code == 200, opened.text
    assert opened.json()["sheet_id"] == "RAB"


def test_a_workbook_over_50_mib_and_a_pdf_over_10_mib_are_too_large(
    first, procurement, drive, ai
):
    drive.file(
        "folder-a", "f-over", "OE Terlalu Besar.xlsx", XLSX_MIME, size=50 * MIB + 1
    )
    drive.file("folder-a", "f-sheet", "Rekap", SHEET_MIME, b"PK" + b"0" * 50 * MIB)
    drive.file("folder-a", "f-pdf", "Form-A5-Besar.pdf", PDF_MIME, size=10 * MIB + 1)
    drive.file("folder-a", "f-data", "Data 1.xlsx", XLSX_MIME, DATA_1)
    ai.kinds["Data 1.xlsx"] = "OE"

    files = by_name(check(first, procurement))

    assert {name: file["problem"] for name, file in files.items()} == {
        "OE Terlalu Besar.xlsx": "TOO_LARGE",
        "Rekap": "TOO_LARGE",
        "Form-A5-Besar.pdf": "TOO_LARGE",
        "Data 1.xlsx": None,
    }
    assert ai.asked == ["Data 1.xlsx"]


def test_a_macro_sheet_is_never_read_for_text():
    macro = workbook(RAB, macro_sheet("Makro1"), macros=True)

    text = [cell for line in workbook_rows(macro) for cell in line]

    assert "OWNER ESTIMATE PEKERJAAN FIKTIF" in text
    assert not any("Makro rahasia" in cell for cell in text)


def test_opening_a_kept_file_needs_the_bytes_the_browser_holds(
    first, procurement, drive, ai
):
    drive.file("folder-a", "f-data", "Data 1.xlsx", XLSX_MIME, DATA_1)
    ai.kinds["Data 1.xlsx"] = "OE"
    file = by_name(check(first, procurement))["Data 1.xlsx"]

    wrong = open_reading(first, file, DATA_1, sha="0" * 64)
    assert (wrong.status_code, code(wrong)) == (409, "DRIVE_FILE_MISMATCH")
    unknown = open_reading(
        first, {**file, "source_url": "/api/drive/files/bukan-id/content"}, b""
    )
    assert (unknown.status_code, code(unknown)) == (422, "INVALID_READING_REQUEST")
    missing = open_reading(
        first,
        {
            **file,
            "source_url": "/api/drive/files/00000000-0000-4000-8000-000000000000/c",
        },
        DATA_1,
    )
    assert (missing.status_code, code(missing)) == (404, "RESOURCE_NOT_FOUND")
    both = first.post(
        "/api/spreadsheet-readings",
        json={
            "filename": "Data 1.xlsx",
            "stored_file": {
                "id": file["source_url"].split("/")[-2],
                "sha256": "0" * 64,
            },
            "drive_file": {"id": file["source_url"].split("/")[-2], "sha256": "0" * 64},
        },
    )
    assert (both.status_code, code(both)) == (422, "INVALID_READING_REQUEST")
    neither = first.post("/api/spreadsheet-readings", json={"filename": "Data 1.xlsx"})
    assert code(neither) == "INVALID_READING_REQUEST"


def test_a_workbook_the_reader_fails_on_is_left_unread_alone(
    first, procurement, drive, reader, ai
):
    karang_a5(drive, reader)
    drive.file("folder-a", "f-data", "Data 1.xlsx", XLSX_MIME, DATA_1)
    drive.file("folder-a", "f-bid", "Penawaran-Karang.xlsx", XLSX_MIME, UNREAD_KARANG)
    drive.file("folder-a", "f-unread", "Data 2.xlsx", XLSX_MIME, UNREAD)
    ai.kinds.update(
        {
            "Data 1.xlsx": "OE",
            "Penawaran-Karang.xlsx": FAILED,
            "Data 2.xlsx": FAILED,
        }
    )

    answer = check(first, procurement)

    assert answer["status"] == "READY", answer
    files = by_name(answer)
    # Its name still places it, so it is taken and read again from the review.
    assert summary(files["Penawaran-Karang.xlsx"]) == {
        "role": "VENDOR_BID",
        "vendor_name": "PT Karang Bahari Fiktif",
        "problem": None,
        "not_read": True,
    }
    # Nothing places this one: it is not taken, and the next check reads it.
    assert summary(files["Data 2.xlsx"]) == {
        "role": "OTHER",
        "vendor_name": None,
        "problem": "NOT_READ",
        "not_read": True,
    }
    assert files["Data 2.xlsx"]["source_url"] is None
    assert summary(files["Data 1.xlsx"])["role"] == "OE"
    taken = take(first, answer["check_id"])
    assert taken.status_code == 201, taken.text
    items = overview(first)["batches"][0]["items"]
    assert [item["file"]["name"] for item in items] == [
        "Data 1.xlsx",
        "Form-A5-Karang.pdf",
        "Penawaran-Karang.xlsx",
    ]

    # Coba lagi on the review reads that one file again.
    ai.kinds["Penawaran-Karang.xlsx"] = "VENDOR_BID"
    again = open_reading(
        first, files["Penawaran-Karang.xlsx"], UNREAD_KARANG, role="VENDOR_BID"
    )
    assert again.status_code == 200, again.text
    assert again.json()["document_kind"] == "VENDOR_BID"
    assert ai.asked.count("Penawaran-Karang.xlsx") == 2

    # Periksa lagi chooses the files the check could not read; the one read
    # since from the review is not asked again.
    ai.kinds["Data 2.xlsx"] = "VENDOR_BID"
    since = taken.json()["batch_id"]
    later = check(first, procurement, since=since)
    assert [f["name"] for f in later["files"]] == [
        "Penawaran-Karang.xlsx",
        "Data 2.xlsx",
    ]
    assert later["files"][1]["role"] == "VENDOR_BID"
    assert ai.asked.count("Data 1.xlsx") == 1
    assert ai.asked.count("Penawaran-Karang.xlsx") == 2


@pytest.mark.parametrize("allowed", [False])
def test_without_external_ai_the_names_still_place_the_workbooks(
    first, procurement, drive, ai, allowed
):
    drive.file("folder-a", "f-oe", "OE-Dermaga.xlsx", XLSX_MIME, DATA_1)
    drive.file("folder-a", "f-data", "Data 1.xlsx", XLSX_MIME, KARANG)
    answer = check(first, procurement)
    files = by_name(answer)
    assert summary(files["OE-Dermaga.xlsx"]) == {
        "role": "OE",
        "vendor_name": None,
        "problem": None,
        "not_read": None,
    }
    assert files["Data 1.xlsx"]["problem"] == "NOT_INPUT"
    assert ai.asked == []
    # The review says the reading is off, as an upload does.
    opened = open_reading(first, files["OE-Dermaga.xlsx"], DATA_1)
    assert (opened.status_code, code(opened)) == (503, "SPREADSHEET_READING_DISABLED")


def test_a_workbook_read_as_no_input_is_not_read_again_when_chosen_again(
    first, procurement, drive, ai, database
):
    from app.modules.extraction.infrastructure.readings import StoredReadings

    drive.file("folder-a", "f-oe", "Data 1.xlsx", XLSX_MIME, DATA_1)
    drive.file("folder-a", "f-list", "Daftar Hadir.xlsx", XLSX_MIME, NOT_A_TABLE)
    ai.kinds.update({"Data 1.xlsx": "OE", "Daftar Hadir.xlsx": "NOT_INPUT"})
    answer = check(first, procurement)
    assert by_name(answer)["Daftar Hadir.xlsx"]["problem"] == "NOT_INPUT"
    # Not offered, yet its bytes are kept with their reading.
    assert by_name(answer)["Daftar Hadir.xlsx"]["source_url"] is None
    time.sleep(0.05)
    StoredReadings(database, unlinked_hours=0.00001).sweep()

    again = check(first, procurement)

    assert by_name(again)["Daftar Hadir.xlsx"]["problem"] == "NOT_INPUT"
    assert ai.asked.count("Daftar Hadir.xlsx") == 1
