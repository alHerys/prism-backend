"""OE Historis from a Google Drive folder through the HTTP API (DEC-027),
against PostgreSQL, with an in-memory Drive (`tests/drive_fake.py`). Every
file and name is invented; nothing leaves the machine."""

import asyncio
import base64
import copy
import hashlib
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.config import Settings
from app.main import create_app
from app.modules.drive.contracts import PDF_MIME, SHEET_MIME, XLSX_MIME
from app.modules.drive.infrastructure.tables import DriveCheckRow
from tests.drive_fake import FakeDrive
from tests.test_bank_data_oe import HISTORICAL, HISTORICAL_SHEET
from tests.test_drive import NamedReader
from tests.test_spreadsheet_documents import xlsx
from tests.test_stored_documents import HTTPS, PROCUREMENT, blank_pdf, code

LINK = "https://drive.google.com/drive/folders/oe-historis"
CHECKS = "/api/bank/drive/checks"
FUNGSI = "Distribution Reliability & Engineering Kalimantan"

OE_2023 = xlsx("oe-2023")
OE_2024 = xlsx("oe-2024")
OE_2025 = xlsx("oe-2025")
DUMMY = {"id": "f-2023", "sha256": "0" * 64, "sheet": HISTORICAL_SHEET}


@pytest.fixture
def drive():
    fake = FakeDrive()
    fake.folder("oe-historis", "OE Historis Fiktif")
    return fake


@pytest.fixture
def reader():
    return NamedReader()


@pytest.fixture
def application(database, tmp_path, drive, reader):
    return create_app(
        Settings(_env_file=None, upload_root=tmp_path / "runtime"),  # pyright: ignore[reportCallIssue]
        database=database,
        form_a5_provider=reader,
        drive_client=drive,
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


def start(client, link=LINK):
    return client.post(CHECKS, json={"link": link})


def wait(client, answer):
    for _ in range(500):
        if answer["status"] != "RUNNING":
            return answer
        time.sleep(0.01)
        answer = client.get(f"{CHECKS}/{answer['check_id']}").json()
    raise AssertionError("check did not finish")


def check(client, link=LINK):
    response = start(client, link)
    assert response.status_code == 202, response.text
    return wait(client, response.json())


def by_name(answer):
    return {f["name"]: f for f in answer["files"]}


def upload(client, content, filename="OE-Historis.xlsx", sheet=None):
    response = client.post(
        HISTORICAL,
        json={
            "filename": filename,
            "content": base64.b64encode(content).decode(),
            "sheet": sheet or HISTORICAL_SHEET,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def reading(client, file, sheet=None):
    """What the browser sends for one OE: the bytes it read at `source_url`,
    and the table its OE reader found in them."""
    content = client.get(file["source_url"])
    assert content.status_code == 200, content.text
    return {
        "id": file["id"],
        "sha256": hashlib.sha256(content.content).hexdigest(),
        "sheet": sheet or HISTORICAL_SHEET,
    }


def take(client, check_id, files):
    return client.post(
        "/api/bank/drive/takes", json={"check_id": check_id, "files": files}
    )


def documents(client):
    return client.get(HISTORICAL).json()["items"]


def sample_folder(drive, reader):
    """OE 2023 to take, OE 2024 already in Bank Data OE, a copy of OE 2023, and
    files that are not OE."""
    drive.file("oe-historis", "f-2023", "OE-Historis-2023.xlsx", XLSX_MIME, OE_2023)
    drive.file("oe-historis", "f-2024", "OE Historis 2024", SHEET_MIME, OE_2024)
    drive.file(
        "oe-historis", "f-2023-copy", "OE-Historis-2023 (1).xlsx", XLSX_MIME, OE_2023
    )
    drive.file(
        "oe-historis",
        "f-a5",
        "Form-A5-Lama.pdf",
        PDF_MIME,
        reader.knows(blank_pdf(marker="A5"), "PT Fiktif"),
    )
    drive.file("oe-historis", "f-notes", "Catatan harga.xlsx", XLSX_MIME, xlsx("n"))
    drive.file("oe-historis", "f-photo", "Foto.png", "image/png", b"\x89PNG")
    drive.folder("f-sub", "Arsip", parent="oe-historis")


# --- checking ----------------------------------------------------------------


def test_a_folder_is_checked_without_a_pengadaan_and_its_link_is_not_kept(
    first, second, drive, reader, database
):
    upload(first, OE_2024, "OE-Historis-2024.xlsx")
    sample_folder(drive, reader)

    answer = check(first)

    assert answer["status"] == "READY"
    assert answer["folder"] == {
        "id": "oe-historis",
        "name": "OE Historis Fiktif",
        "url": "https://drive.google.com/drive/folders/oe-historis",
    }
    assert "used_by" not in answer
    files = by_name(answer)
    assert list(files) == [
        "OE-Historis-2023.xlsx",
        "OE Historis 2024",
        "OE-Historis-2023 (1).xlsx",
        "Form-A5-Lama.pdf",
        "Catatan harga.xlsx",
        "Foto.png",
        "Arsip",
    ]
    summary = {
        name: (f["format"], f["role"], f["problem"], f["already_present"])
        for name, f in files.items()
    }
    assert summary == {
        "OE-Historis-2023.xlsx": ("XLSX", "OE", None, False),
        # "Sudah ada": the same contents are an OE Historis already.
        "OE Historis 2024": ("GOOGLE_SHEET", "OE", None, True),
        # "Berkas kembar".
        "OE-Historis-2023 (1).xlsx": ("XLSX", "OE", "DUPLICATE", False),
        # "Tidak dipakai".
        "Form-A5-Lama.pdf": ("PDF", "FORM_A5", "NOT_INPUT", False),
        "Catatan harga.xlsx": ("XLSX", "OTHER", "NOT_INPUT", False),
        "Foto.png": ("OTHER", "OTHER", "UNSUPPORTED_FORMAT", False),
        "Arsip": ("FOLDER", "OTHER", "SUBFOLDER", False),
    }
    oe = files["OE-Historis-2023.xlsx"]
    assert oe["byte_size"] == len(OE_2023) and oe["vendor_name"] is None
    assert oe["sheets"] == ["Fictional"]
    assert oe["source_url"].startswith("/api/drive/files/")
    assert files["OE Historis 2024"]["source_url"].startswith("/api/drive/files/")
    assert files["OE-Historis-2023 (1).xlsx"]["source_url"] is None
    # Only the OE workbooks are downloaded; the subfolder is never opened, and
    # no PDF goes to the Form A5 reader.
    downloads = sorted(i for op, i in drive.calls if op == "download")
    assert downloads == ["f-2023", "f-2023-copy", "f-2024"]
    assert ("list", "f-sub") not in drive.calls
    # Another Akun reads the same check.
    assert second.get(f"{CHECKS}/{answer['check_id']}").json() == answer
    with database.transaction() as db:
        row = db.get(DriveCheckRow, answer["check_id"])
        assert row is not None
        assert (row.procurement_id, row.link, row.listing) == (None, None, [])


@pytest.mark.parametrize(
    ("link", "error"),
    [
        ("bukan link", "NOT_A_DRIVE_LINK"),
        ("https://drive.google.com/file/d/abc/view", "FILE_NOT_FOLDER"),
        ("https://drive.google.com/drive/my-drive", "NO_FOLDER_IN_LINK"),
    ],
)
def test_a_link_that_names_no_folder_is_refused_without_asking_drive(
    first, drive, link, error
):
    assert start(first, link).json() == {"status": "FAILED", "error_code": error}
    assert drive.calls == []


def test_drive_failures_are_the_folder_pengadaan_codes(first, drive):
    drive.folder("empty")
    empty = "https://drive.google.com/drive/folders/empty"
    assert check(first, empty) == {"status": "FAILED", "error_code": "FOLDER_EMPTY"}
    drive.fail("get", "oe-historis", "NOT_FOUND")
    assert check(first) == {"status": "FAILED", "error_code": "FOLDER_NOT_ACCESSIBLE"}


def test_without_a_service_account_key_drive_is_never_called(
    database, tmp_path, session_for
):
    application = create_app(
        Settings(_env_file=None, upload_root=tmp_path / "runtime"),  # pyright: ignore[reportCallIssue]
        database=database,
    )
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client)
        answer = start(client).json()
    assert answer == {"status": "FAILED", "error_code": "CHECK_INTERRUPTED"}


def test_a_check_reports_its_progress_and_batal_stops_it(first, drive, reader):
    sample_folder(drive, reader)
    drive.gate = asyncio.Event()
    started = start(first).json()
    assert started["status"] == "RUNNING"
    path = f"{CHECKS}/{started['check_id']}"
    for _ in range(300):
        progress = first.get(path).json()
        if progress["progress"]["total"]:
            break
        time.sleep(0.01)
    # The three OE workbooks are read; the other files need no reading.
    assert progress == {
        "status": "RUNNING",
        "check_id": started["check_id"],
        "progress": {"read": 0, "total": 3},
    }
    assert first.delete(path).status_code == 204
    assert first.get(path).json() == {
        "status": "FAILED",
        "error_code": "CHECK_INTERRUPTED",
    }
    # Nothing of a stopped check can be taken.
    response = take(first, started["check_id"], [DUMMY])
    assert (response.status_code, code(response)) == (409, "DRIVE_CHECK_NOT_READY")


def test_checks_of_oe_historis_and_of_a_pengadaan_stay_apart(first, drive, reader):
    sample_folder(drive, reader)
    answer = check(first)
    procurement = first.post("/api/procurements", json=PROCUREMENT).json()["id"]
    other = f"/api/procurements/{procurement}/drive/checks/{answer['check_id']}"
    assert code(first.get(other)) == "DRIVE_CHECK_NOT_FOUND"
    pengadaan = first.post("/api/drive/takes", json={"check_id": answer["check_id"]})
    assert (pengadaan.status_code, code(pengadaan)) == (404, "DRIVE_CHECK_NOT_FOUND")
    pengadaan_check = first.post(
        f"/api/procurements/{procurement}/drive/checks", json={"link": LINK}
    ).json()
    response = first.get(f"{CHECKS}/{pengadaan_check['check_id']}")
    assert (response.status_code, code(response)) == (404, "DRIVE_CHECK_NOT_FOUND")


def test_drive_routes_of_bank_data_oe_need_a_session(application):
    with TestClient(application, base_url=HTTPS) as client:
        assert start(client).status_code == 401
        unknown = "00000000-0000-4000-8000-000000000000"
        assert take(client, unknown, [DUMMY]).status_code == 401
        assert (
            client.get(f"{CHECKS}/00000000-0000-4000-8000-000000000000").status_code
            == 401
        )


# --- Ambil berkas --------------------------------------------------------------


def test_taking_makes_one_draft_per_oe_with_the_fungsi_of_its_kop(
    first, second, drive, reader
):
    upload(first, OE_2024, "OE-Historis-2024.xlsx")
    sample_folder(drive, reader)
    drive.file("oe-historis", "f-2025", "OE 2025", SHEET_MIME, OE_2025)
    answer = check(first)
    files = by_name(answer)
    without_kop = copy.deepcopy(HISTORICAL_SHEET)
    del without_kop["heading"]

    response = take(
        second,
        answer["check_id"],
        [
            reading(second, files["OE 2025"], without_kop),
            reading(second, files["OE-Historis-2023.xlsx"]),
        ],
    )

    assert response.status_code == 201, response.text
    taken = response.json()["items"]
    # In the folder's order; a Google Sheet is kept as an XLSX.
    assert [d["filename"] for d in taken] == ["OE-Historis-2023.xlsx", "OE 2025.xlsx"]
    assert [d["status"] for d in taken] == ["DRAFT", "DRAFT"]
    assert [d["function_name"] for d in taken] == [FUNGSI, None]
    assert [d["sha256"] for d in taken] == [
        hashlib.sha256(OE_2023).hexdigest(),
        hashlib.sha256(OE_2025).hexdigest(),
    ]
    assert {d["uploaded_by"]["name"] for d in taken} == {"Evaluator Dua"}
    assert taken[0]["item_count"] == 3 and taken[0]["period"] is None
    original = first.get(f"{HISTORICAL}/{taken[0]['id']}/content")
    assert original.content == OE_2023
    activities = first.get("/api/activities").json()["items"]
    assert [a["summary"] for a in activities[:2]] == [
        "OE 2025.xlsx diambil dari Folder Drive",
        "OE-Historis-2023.xlsx diambil dari Folder Drive",
    ]
    assert {a["module"] for a in activities[:2]} == {"BANK"}
    assert LINK not in str(activities)
    # Checked again, both are "Sudah ada" and nothing is left to take.
    again = check(first)
    assert [f["already_present"] for f in again["files"][:2]] == [True, True]
    assert code(take(first, again["check_id"], [DUMMY])) == "NOTHING_TO_TAKE"


def test_taking_names_exactly_the_oe_of_the_preview(first, drive, reader):
    upload(first, OE_2024, "OE-Historis-2024.xlsx")
    sample_folder(drive, reader)
    drive.file("oe-historis", "f-2025", "OE 2025.xlsx", XLSX_MIME, OE_2025)
    answer = check(first)
    files = by_name(answer)
    oe_2023 = reading(first, files["OE-Historis-2023.xlsx"])
    oe_2024 = reading(first, files["OE Historis 2024"])
    oe_2025 = reading(first, files["OE 2025.xlsx"])
    cases = [
        [oe_2023],
        [oe_2023, oe_2024],
        [oe_2023, oe_2025, oe_2025],
        [oe_2023, {**oe_2025, "id": "f-notes"}],
    ]
    for files_sent in cases:
        response = take(first, answer["check_id"], files_sent)
        assert (response.status_code, code(response)) == (
            422,
            "DRIVE_TAKE_MISMATCH",
        ), files_sent
    # The table must be read from the bytes PRISM kept.
    response = take(
        first, answer["check_id"], [{**oe_2023, "sha256": "0" * 64}, oe_2025]
    )
    assert (response.status_code, code(response)) == (409, "DRIVE_FILE_MISMATCH")
    broken = {**oe_2023, "sheet": {"name": "OE"}}
    assert code(take(first, answer["check_id"], [broken, oe_2025])) == "INVALID_SHEET"
    assert [d["filename"] for d in documents(first)] == ["OE-Historis-2024.xlsx"]


def test_an_oe_entering_bank_data_oe_after_the_check_fails_the_whole_take(
    first, second, drive, reader
):
    drive.file("oe-historis", "f-2023", "OE-Historis-2023.xlsx", XLSX_MIME, OE_2023)
    drive.file("oe-historis", "f-2025", "OE-Historis-2025.xlsx", XLSX_MIME, OE_2025)
    answer = check(first)
    readings = [reading(first, f) for f in answer["files"]]
    # Another Akun uploads the second OE meanwhile.
    upload(second, OE_2025, "OE-Historis-2025.xlsx")

    response = take(first, answer["check_id"], readings)

    # The first OE was already a Draft in this take; nothing of it is kept.
    assert (response.status_code, code(response)) == (409, "ALREADY_IN_BANK")
    assert [d["filename"] for d in documents(first)] == ["OE-Historis-2025.xlsx"]
    summaries = [a["summary"] for a in first.get("/api/activities").json()["items"]]
    assert not any("Folder Drive" in s for s in summaries)
    # Checked again, the preview marks it "Sudah ada" and the rest can be taken.
    again = check(first)
    assert [f["already_present"] for f in again["files"]] == [False, True]
    retried = take(first, again["check_id"], [reading(first, again["files"][0])])
    assert retried.status_code == 201, retried.text


def test_a_storage_failure_in_the_middle_keeps_nothing(
    first, drive, reader, application, database
):
    drive.file("oe-historis", "f-2023", "OE-Historis-2023.xlsx", XLSX_MIME, OE_2023)
    drive.file("oe-historis", "f-2025", "OE-Historis-2025.xlsx", XLSX_MIME, OE_2025)
    answer = check(first)
    readings = [reading(first, f) for f in answer["files"]]
    store = application.state.original_files
    original_put = store.put
    puts = []

    def failing_put(key, content, content_type):
        from app.modules.documents.application.ports import StorageUnavailable

        puts.append(key)
        if len(puts) == 2:
            raise StorageUnavailable()
        return original_put(key, content, content_type)

    store.put = failing_put
    try:
        response = take(first, answer["check_id"], readings)
    finally:
        store.put = original_put

    assert (response.status_code, code(response)) == (503, "DOCUMENT_STORAGE_FAILED")
    assert len(puts) == 2
    assert documents(first) == []
    from app.modules.bank_data_oe.infrastructure.tables import HistoricalOERow

    with database.transaction() as db:
        assert db.scalar(select(func.count()).select_from(HistoricalOERow)) == 0
    # The same check can still be taken once storage works.
    assert take(first, answer["check_id"], readings).status_code == 201
    # Taken once, the check has nothing left.
    assert code(take(first, answer["check_id"], readings)) == "ALREADY_IN_BANK"
