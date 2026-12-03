"""OE Historis read by the server's spreadsheet reader (data-contracts §21,
§22): an upload sends the table the reader answered, and a Drive folder of OE
Historis has its workbooks read during the check, so that an old OE of any
name and shape enters Bank Data OE. A fake AI and an in-memory Drive; every
file and name is invented and nothing leaves the machine."""

import base64
import hashlib

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.modules.drive.contracts import SHEET_MIME, XLS_MIME, XLSM_MIME, XLSX_MIME
from app.modules.extraction.contracts import ExtractionFailed
from tests.drive_fake import FakeDrive
from tests.linked_workbook import linked_workbook
from tests.test_bank_drive import by_name, check, take
from tests.test_bank_drive import documents as historical_documents
from tests.test_drive import NamedReader
from tests.test_drive_reading import FolderAI
from tests.test_spreadsheet_reading import (
    HEADER,
    RAB,
    RAB_XLS,
    macro_sheet,
    number,
    row,
    sheet,
    workbook,
)
from tests.test_spreadsheet_reading import text as cell
from tests.test_stored_documents import HTTPS, code
from tests.xls_builder import XlsSheet, make_xls

HISTORICAL = "/api/bank/historical-documents"
FUNGSI = "Distribution Reliability & Engineering Kalimantan"
FAILED = ExtractionFailed("PROVIDER_UNAVAILABLE")


def old_oe(note: str, *, material_amount: str = "3000000") -> bytes:
    """An invented old OE: a kop naming a Fungsi, the table the fake AI
    answers (`ANSWER` of the reader tests), and a note that makes the file its
    own. A Jumlah Material other than 2 × 1 500 000 fails a check."""
    return workbook(
        sheet(
            "RAB",
            row(1, cell("A1", "OWNER ESTIMATE PEKERJAAN FIKTIF"), cell("E1", note)),
            row(2, cell("A2", FUNGSI)),
            HEADER,
            row(4, cell("A4", "I"), cell("B4", "PEKERJAAN PERSIAPAN")),
            row(
                5,
                cell("A5", "1"),
                cell("B5", "Mobilisasi alat"),
                number("C5", "2"),
                cell("D5", "ls"),
                number("E5", "1500000"),
                number("F5", "250000.5"),
                number("G5", material_amount),
                number("H5", "500001"),
            ),
            row(6, cell("B6", "TOTAL"), number("H6", "3500001")),
        )
    )


@pytest.fixture
def ai():
    return FolderAI({})


@pytest.fixture
def drive():
    fake = FakeDrive()
    fake.folder("oe-historis", "OE Historis Fiktif")
    return fake


@pytest.fixture
def first(database, tmp_path, drive, ai, session_for):
    application = create_app(
        Settings(  # pyright: ignore[reportCallIssue]
            _env_file=None,
            upload_root=tmp_path / "runtime",
            extraction_external_allowed=True,
        ),
        database=database,
        form_a5_provider=NamedReader(),
        drive_client=drive,
        spreadsheet_client=ai,
    )
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client, name="Evaluator Satu")
        yield client


def read(client, body: dict):
    response = client.post("/api/spreadsheet-readings", json={**body, "role": "OE"})
    assert response.status_code == 200, response.text
    reading = response.json()
    return next(s for s in reading["sheets"] if s["id"] == reading["sheet_id"])


def read_file(client, filename: str, content: bytes):
    return read(
        client,
        {"filename": filename, "content": base64.b64encode(content).decode()},
    )


def read_kept(client, file):
    """The browser reading a checked OE by naming the bytes PRISM keeps."""
    content = client.get(file["source_url"]).content
    return read(
        client,
        {
            "filename": file["name"],
            "drive_file": {
                "id": file["source_url"].split("/")[-2],
                "sha256": hashlib.sha256(content).hexdigest(),
            },
        },
    ), hashlib.sha256(content).hexdigest()


# --- upload ------------------------------------------------------------------


def test_an_uploaded_oe_historis_keeps_the_readers_table_kop_and_labels(first, ai):
    content = old_oe("Arsip 2019", material_amount="3000001")
    ai.kinds["Arsip 2019.xlsx"] = "OE"
    table = read_file(first, "Arsip 2019.xlsx", content)

    response = first.post(
        HISTORICAL,
        json={
            "filename": "Arsip 2019.xlsx",
            "content": base64.b64encode(content).decode(),
            "sheet": table,
        },
    )

    assert response.status_code == 201, response.text
    document = response.json()
    assert document["status"] == "DRAFT"
    # The Fungsi its kop names, as for a table the browser read.
    assert document["function_name"] == FUNGSI
    assert document["sheet_name"] == "RAB"
    assert document["items"] == [
        {
            "description": "Mobilisasi alat",
            "unit": "ls",
            "material": "1500000",
            "services": "250000.5",
            "location": "RAB · B5",
            # The reader's label goes with the Item Pekerjaan it is on.
            "checks": [
                {
                    "code": "MATERIAL_AMOUNT",
                    "reason": "Volume × harga Material ≠ jumlah",
                }
            ],
        }
    ]
    # Read again, the same contents are "Sudah ada".
    again = first.post(
        HISTORICAL,
        json={
            "filename": "Salinan.xlsx",
            "content": base64.b64encode(content).decode(),
            "sheet": table,
        },
    )
    assert code(again) == "ALREADY_IN_BANK"


MIB = 1024 * 1024


def test_an_oe_historis_of_50_mib_is_uploaded_and_one_over_is_refused(first, ai):
    base = old_oe("Arsip Besar")
    big = linked_workbook(base, 50 * MIB)
    ai.kinds["Arsip Besar.xlsx"] = "OE"
    table = read_file(first, "Arsip Besar.xlsx", big)

    def upload(content: bytes):
        return first.post(
            HISTORICAL,
            json={
                "filename": "Arsip Besar.xlsx",
                "content": base64.b64encode(content).decode(),
                "sheet": table,
            },
        )

    response = upload(big)
    assert response.status_code == 201, response.text
    assert response.json()["byte_size"] == 50 * MIB
    over = upload(linked_workbook(base, 50 * MIB + 1))
    assert (over.status_code, code(over)) == (413, "DOCUMENT_TOO_LARGE")


# --- Drive folder --------------------------------------------------------------


def test_a_folder_of_oe_historis_is_read_and_taken_without_reading_again(
    first, drive, ai
):
    files_in = {
        # Named anything: the reader says what each is.
        "Data 2019.xlsx": (XLSX_MIME, old_oe("2019"), "OE"),
        "Lampiran": (SHEET_MIME, old_oe("lampiran"), "OE"),
        "OE Lumut.xlsx": (XLSX_MIME, old_oe("lumut"), "VENDOR_BID"),
        "Daftar hadir.xlsx": (XLSX_MIME, old_oe("hadir"), "NOT_INPUT"),
        # Not read: the name still says an OE; the other says nothing.
        "OE 2020.xlsx": (XLSX_MIME, old_oe("2020"), FAILED),
        "Arsip.xlsx": (XLSX_MIME, old_oe("arsip"), FAILED),
    }
    for index, (name, (mime, content, kind)) in enumerate(files_in.items()):
        drive.file("oe-historis", f"f-{index}", name, mime, content)
        ai.kinds["Lampiran.xlsx" if name == "Lampiran" else name] = kind

    answer = check(first)

    assert answer["status"] == "READY", answer
    files = by_name(answer)
    summary = {
        name: (f["role"], f["problem"], f.get("not_read"), f["source_url"] is not None)
        for name, f in files.items()
    }
    assert summary == {
        "Data 2019.xlsx": ("OE", None, None, True),
        "Lampiran": ("OE", None, None, True),
        # "Bukan OE".
        "OE Lumut.xlsx": ("VENDOR_BID", None, None, False),
        "Daftar hadir.xlsx": ("OTHER", "NOT_INPUT", None, False),
        "OE 2020.xlsx": ("OE", None, True, True),
        "Arsip.xlsx": ("OTHER", "NOT_READ", True, False),
    }
    assert sorted(ai.asked) == sorted(ai.kinds)

    # The preview reads each OE by naming the kept file: the kept answer, no AI.
    ai.kinds["OE 2020.xlsx"] = "OE"
    readings = []
    for name in ("Data 2019.xlsx", "Lampiran", "OE 2020.xlsx"):
        table, sha256 = read_kept(first, files[name])
        readings.append({"id": files[name]["id"], "sha256": sha256, "sheet": table})
    # Only the file the check could not read is asked again.
    assert sorted(ai.asked) == sorted([*ai.kinds, "OE 2020.xlsx"])

    response = take(first, answer["check_id"], readings)

    assert response.status_code == 201, response.text
    taken = response.json()["items"]
    assert [d["filename"] for d in taken] == [
        "Data 2019.xlsx",
        "Lampiran.xlsx",
        "OE 2020.xlsx",
    ]
    assert {d["function_name"] for d in taken} == {FUNGSI}
    assert {d["status"] for d in taken} == {"DRAFT"}
    assert len(historical_documents(first)) == 3
    # Checked again: "Sudah ada"; only the file no one could read is asked again.
    asked = len(ai.asked)
    again = by_name(check(first))
    assert again["Data 2019.xlsx"]["already_present"] is True
    assert ai.asked[asked:] == ["Arsip.xlsx"]


# --- .xlsm and .xls ------------------------------------------------------------


def test_an_old_oe_in_xls_or_xlsm_is_uploaded_and_taken_as_it_is(first, drive, ai):
    old = make_xls(RAB_XLS)
    macro = workbook(RAB, macro_sheet("Makro1"), macros=True)
    for name in (
        "Arsip Lama.xls",
        "Arsip Makro.xlsm",
        "Data Lama.xls",
        "Data Makro.xlsm",
    ):
        ai.kinds[name] = "OE"

    # An upload is kept under its own content type.
    for name, content, content_type in (
        ("Arsip Lama.xls", old, XLS_MIME),
        ("Arsip Makro.xlsm", macro, XLSM_MIME),
    ):
        table = read_file(first, name, content)
        response = first.post(
            HISTORICAL,
            json={
                "filename": name,
                "content": base64.b64encode(content).decode(),
                "sheet": table,
            },
        )
        assert response.status_code == 201, response.text
        original = first.get(f"{HISTORICAL}/{response.json()['id']}/content")
        assert original.content == content
        assert original.headers["content-type"] == content_type

    # A folder's .xls and .xlsm are read in the check and taken as they are.
    old_2 = make_xls(RAB_XLS, XlsSheet("Catatan", cells={(0, 0): "kedua"}))
    macro_2 = workbook(RAB, macro_sheet("Makro2"), macros=True)
    drive.file("oe-historis", "f-old", "Data Lama.xls", XLS_MIME, old_2)
    drive.file("oe-historis", "f-macro", "Data Makro.xlsm", XLSM_MIME, macro_2)
    answer = check(first)
    files = by_name(answer)
    assert [(f["format"], f["role"], f["problem"]) for f in files.values()] == [
        ("XLSX", "OE", None),
        ("XLSX", "OE", None),
    ]
    readings = []
    for name in ("Data Lama.xls", "Data Makro.xlsm"):
        table, sha256 = read_kept(first, files[name])
        readings.append({"id": files[name]["id"], "sha256": sha256, "sheet": table})

    response = take(first, answer["check_id"], readings)

    assert response.status_code == 201, response.text
    taken = response.json()["items"]
    assert [d["filename"] for d in taken] == ["Data Lama.xls", "Data Makro.xlsm"]
    for document, content, content_type in zip(
        taken, (old_2, macro_2), (XLS_MIME, XLSM_MIME), strict=True
    ):
        original = first.get(f"{HISTORICAL}/{document['id']}/content")
        assert original.content == content
        assert original.headers["content-type"] == content_type
