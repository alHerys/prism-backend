"""Steps that name a stored upload instead of sending the file again
(data-contracts §23.5): reading a workbook, saving an OE, a Rincian
Penawaran or an OE Historis with only the table's `sheet_id`, finishing an OE
Workspace, and the Form A5 PDF upload and reading.

Every workbook and PDF is built here with invented content. A fake AI answers
the structure and counts how often it is asked; a fake Form A5 provider reads
the PDF. Nothing reaches Gemini.
"""

import base64
import hashlib
import json
import threading
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from app.core.config import Settings
from app.main import create_app
from app.modules.documents.contracts import DocumentError
from app.modules.documents.infrastructure.original_files import LocalOriginalFiles
from app.modules.documents.infrastructure.tables import StoredUploadRow
from app.modules.extraction.infrastructure.readings import StoredReadings
from app.modules.extraction.infrastructure.tables import SpreadsheetReadingRow
from tests.test_oe_workspace import PRICES, TREE, WRITTEN_SHEET, workspace_path
from tests.test_oe_workspace import save as save_workspace
from tests.test_spreadsheet_documents import xlsx
from tests.test_spreadsheet_reading import ANSWER, RAB, FakeAI, row, sheet, workbook
from tests.test_spreadsheet_reading import text as cell
from tests.test_stored_documents import PROCUREMENT, FakeProvider, blank_pdf, code
from tests.test_stored_uploads import HTTPS, pieces, put, send, sha, start

BOOK = workbook(RAB, sheet("Catatan", row(1, cell("A1", "Berkas langkah fiktif"))))
PDF = blank_pdf(3, marker="Form A5 langkah fiktif")
HISTORICAL = "/api/bank/historical-documents"


@pytest.fixture
def ai():
    return FakeAI(ANSWER)


@pytest.fixture
def provider():
    return FakeProvider()


@pytest.fixture
def application(database, tmp_path, ai, provider):
    return create_app(
        Settings(  # pyright: ignore[reportCallIssue]
            _env_file=None,
            upload_root=tmp_path / "runtime",
            extraction_external_allowed=True,
        ),
        database=database,
        spreadsheet_client=ai,
        form_a5_provider=provider,
        original_files=LocalOriginalFiles(tmp_path / "originals"),
    )


@pytest.fixture
def first(application, session_for):
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client, name="Dewi Evaluator")
        yield client


@pytest.fixture
def second(application, session_for):
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client, name="Raka Evaluator")
        yield client


@pytest.fixture
def owner(first):
    procurement = first.post("/api/procurements", json=PROCUREMENT).json()
    vendor = first.post(
        f"/api/procurements/{procurement['id']}/vendors", json={"name": "PT Satu"}
    ).json()
    return procurement["id"], vendor["id"]


def stored(client, content: bytes = BOOK, **options) -> dict:
    """Sends `content` in parts; the reference that names it."""
    answer = send(client, content, **options)
    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "COMPLETE"
    return {"id": answer.json()["id"], "sha256": sha(content)}


def read(client, named: dict, *, role="OE", filename="OE Fiktif.xlsx"):
    return client.post(
        "/api/spreadsheet-readings",
        json={"filename": filename, "stored_file": named, "role": role},
    )


def save(client, procurement_id, named, *, role="OE", **extra):
    body = {
        "role": role,
        "filename": "OE Fiktif.xlsx",
        "stored_file": named,
        **extra,
    }
    return client.post(f"/api/procurements/{procurement_id}/spreadsheets", json=body)


def table_of(client, document: dict) -> dict:
    return client.get(
        f"/api/procurements/{document['procurement_id']}"
        f"/documents/{document['id']}/spreadsheet"
    ).json()["candidate"]


def by_hand(database, statement: str, **values) -> None:
    with database.transaction() as db:
        db.execute(text(statement), values)


def readings(database) -> int:
    with database.transaction() as db:
        return db.scalar(select(func.count()).select_from(SpreadsheetReadingRow))


def touched_hours_ago(database, hours: float) -> None:
    by_hand(
        database,
        "UPDATE stored_uploads SET touched_at = now() - make_interval(hours => :h)",
        h=hours,
    )


def hours_since_touched(database, upload_id: str) -> float:
    with database.transaction() as db:
        return db.scalar(
            select(
                func.extract("epoch", func.now() - StoredUploadRow.touched_at) / 3600
            ).where(StoredUploadRow.id == uuid.UUID(upload_id))
        )


# --- reading ---------------------------------------------------------------------


def test_a_stored_upload_named_again_is_read_from_the_kept_answer(first, ai):
    named = stored(first)

    by_name = read(first, named)
    again = read(first, named)

    assert by_name.status_code == 200, by_name.text
    assert by_name.json() == again.json()
    assert by_name.json()["sheet_id"] == "RAB"
    # The second reading used the answer kept by the first.
    assert len(ai.requests) == 1


def test_the_streamed_reading_takes_a_stored_upload_too(first, second):
    named = stored(first)

    with first.stream(
        "POST",
        "/api/spreadsheet-readings/stream",
        json={"filename": "OE Fiktif.xlsx", "stored_file": named, "role": "OE"},
    ) as response:
        body = "".join(response.iter_text())
    assert "event: result" in body

    with second.stream(
        "POST",
        "/api/spreadsheet-readings/stream",
        json={"filename": "OE Fiktif.xlsx", "stored_file": named, "role": "OE"},
    ) as response:
        refused = "".join(response.iter_text())
    assert "event: error" in refused
    assert '"code":"STORED_FILE_NOT_FOUND"' in refused.replace(" ", "")


def test_a_reading_names_the_file_one_way_only(first):
    named = stored(first)

    both = first.post(
        "/api/spreadsheet-readings",
        json={
            "filename": "OE Fiktif.xlsx",
            "drive_file": {"id": str(uuid.uuid4()), "sha256": named["sha256"]},
            "stored_file": named,
        },
    )
    neither = first.post(
        "/api/spreadsheet-readings", json={"filename": "OE Fiktif.xlsx"}
    )

    for response in (both, neither):
        assert (response.status_code, code(response)) == (
            422,
            "INVALID_READING_REQUEST",
        )


# --- who may name it, and when ---------------------------------------------------


def test_an_upload_of_another_akun_unknown_or_swept_is_not_found(
    first, second, database, application
):
    named = stored(first)
    unknown = {"id": str(uuid.uuid4()), "sha256": named["sha256"]}

    for client, reference in ((second, named), (first, unknown)):
        response = read(client, reference)
        assert (response.status_code, code(response)) == (404, "STORED_FILE_NOT_FOUND")

    touched_hours_ago(database, 30)
    application.state.stored_uploads.sweep()
    swept = read(first, named)
    assert (swept.status_code, code(swept)) == (404, "STORED_FILE_NOT_FOUND")


def test_an_upload_unfinished_refused_or_of_other_bytes_is_told_apart(first):
    named = stored(first)
    other = read(first, {**named, "sha256": "a" * 64})
    assert (other.status_code, code(other)) == (409, "STORED_FILE_MISMATCH")

    second_book = workbook(RAB, sheet("Lain", row(1, cell("A1", "belum utuh"))))
    receiving = start(first, second_book).json()
    put(first, receiving["id"], 1, pieces(second_book)[0])
    unfinished = read(first, {"id": receiving["id"], "sha256": sha(second_book)})
    assert (unfinished.status_code, code(unfinished)) == (409, "STORED_FILE_INCOMPLETE")

    damaged = b"PK\x03\x04" + b"rusak" * 400
    upload_id = start(first, damaged).json()["id"]
    refused = send(first, damaged)
    assert refused.status_code == 422
    # Named again, a refused upload answers its own refusal.
    again = read(first, {"id": upload_id, "sha256": sha(damaged)})
    assert (again.status_code, code(again)) == (422, code(refused))


def test_a_pdf_is_not_a_workbook_and_a_workbook_is_not_a_pdf(first, owner):
    pdf = stored(first, PDF, kind="PDF", filename="A5.pdf")
    book = stored(first)

    as_workbook = read(first, pdf)
    as_pdf = upload_pdf(first, owner, book)

    assert (as_workbook.status_code, code(as_workbook)) == (415, "UNSUPPORTED_DOCUMENT")
    assert (as_pdf.status_code, code(as_pdf)) == (415, "UNSUPPORTED_DOCUMENT")


def test_naming_an_upload_keeps_it_for_another_unused_period(
    first, database, application
):
    named = stored(first)
    touched_hours_ago(database, 20)

    assert read(first, named).status_code == 200

    assert hours_since_touched(database, named["id"]) < 0.1
    application.state.stored_uploads.unused_hours = 24
    application.state.stored_uploads.sweep()
    assert read(first, named).status_code == 200


def test_a_step_waits_for_a_sweep_that_holds_the_upload_then_finds_none(
    first, database, application
):
    named = stored(first)
    with database.transaction() as db:
        account_id = db.scalar(
            select(StoredUploadRow.account_id).where(
                StoredUploadRow.id == uuid.UUID(named["id"])
            )
        )
    uploads = application.state.stored_uploads
    outcome: dict = {}

    class Akun:
        id = account_id

    def take():
        try:
            uploads.take(Akun, uuid.UUID(named["id"]), named["sha256"], "SPREADSHEET")
            outcome["taken"] = True
        except DocumentError as exc:
            outcome["code"] = exc.code

    # As the sweep does: the row locked and deleted, not yet committed.
    with database.transaction() as sweep:
        sweep.execute(
            text("SELECT id FROM stored_uploads WHERE id = :id FOR UPDATE"),
            {"id": named["id"]},
        )
        sweep.execute(
            text("DELETE FROM stored_uploads WHERE id = :id"), {"id": named["id"]}
        )
        step = threading.Thread(target=take)
        step.start()
        step.join(0.5)
        assert step.is_alive()
    step.join(5)

    assert outcome == {"code": "STORED_FILE_NOT_FOUND"}


# --- saving an OE or a Rincian Penawaran ---------------------------------------------


def test_an_oe_saved_by_sheet_id_keeps_the_table_the_reading_answered(first, owner, ai):
    named = stored(first)
    reading = read(first, named).json()

    response = save(first, owner[0], named, sheet_id=reading["sheet_id"])

    assert response.status_code == 201, response.text
    document = response.json()
    assert document["sha256"] == sha(BOOK)
    assert document["original_filename"] == "OE Fiktif.xlsx"
    chosen = next(s for s in reading["sheets"] if s["id"] == reading["sheet_id"])
    assert table_of(first, document) == chosen
    # The kept answer was used: the AI was asked once, for the reading.
    assert len(ai.requests) == 1
    original = first.get(
        f"/api/procurements/{owner[0]}/documents/{document['id']}/content"
    )
    assert original.content == BOOK


def test_a_reading_gone_is_read_again_before_the_oe_is_saved(
    first, owner, ai, database
):
    named = stored(first)
    reading = read(first, named).json()
    by_hand(database, "DELETE FROM spreadsheet_readings")

    response = save(first, owner[0], named, sheet_id="RAB")

    assert response.status_code == 201, response.text
    assert len(ai.requests) == 2
    assert table_of(first, response.json()) == reading["sheets"][0]


def test_a_rincian_penawaran_is_saved_by_sheet_id_with_its_own_warnings(
    first, owner, ai
):
    named = stored(first)
    reading = read(first, named, role="VENDOR_BID").json()

    response = save(
        first, owner[0], named, role="VENDOR_BID", vendor_id=owner[1], sheet_id="RAB"
    )

    assert response.status_code == 201, response.text
    assert table_of(first, response.json()) == reading["sheets"][0]
    assert len(ai.requests) == 1


def test_a_table_prism_wrote_itself_is_still_sent_with_the_stored_upload(
    first, owner, ai
):
    named = stored(first)
    table = read(first, named).json()["sheets"][0]
    table["warnings"] = []

    response = save(first, owner[0], named, sheet=table)

    assert response.status_code == 201, response.text
    assert table_of(first, response.json()) == table


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({}, id="neither"),
        pytest.param({"sheet_id": "RAB", "sheet": "TABLE"}, id="both"),
    ],
)
def test_a_save_names_its_table_one_way_only(first, owner, extra):
    named = stored(first)
    table = read(first, named).json()["sheets"][0]
    if extra.get("sheet") == "TABLE":
        extra = {**extra, "sheet": table}

    response = save(first, owner[0], named, **extra)

    assert (response.status_code, code(response)) == (422, "INVALID_SHEET")


def test_a_sheet_id_needs_a_stored_upload_and_a_file_one_way_only(first, owner):
    named = stored(first)
    drive_file = {"id": str(uuid.uuid4()), "sha256": named["sha256"]}

    with_drive_file = first.post(
        f"/api/procurements/{owner[0]}/spreadsheets",
        json={
            "role": "OE",
            "filename": "OE.xlsx",
            "drive_file": drive_file,
            "sheet_id": "RAB",
        },
    )
    both_files = save(first, owner[0], named, drive_file=drive_file, sheet_id="RAB")

    for response in (with_drive_file, both_files):
        assert (response.status_code, code(response)) == (422, "INVALID_SHEET")


def test_a_sheet_id_the_reading_does_not_hold_is_refused(first, owner):
    named = stored(first)

    response = save(first, owner[0], named, sheet_id="Tidak Ada")

    assert (response.status_code, code(response)) == (422, "SHEET_NOT_IN_READING")


def test_saving_with_another_akuns_upload_saves_nothing(first, second, owner):
    named = stored(first)

    response = save(second, owner[0], named, sheet_id="RAB")

    assert (response.status_code, code(response)) == (404, "STORED_FILE_NOT_FOUND")
    assert first.get(f"/api/procurements/{owner[0]}/documents").json()["items"] == []


def test_a_save_refused_for_an_oe_workspace_draft_is_not_read(first, owner, ai):
    named = stored(first)
    assert save_workspace(first, owner[0], TREE).status_code == 200

    response = save(first, owner[0], named, sheet_id="RAB")

    assert (response.status_code, code(response)) == (409, "OE_WORKSPACE_DRAFT")
    assert ai.requests == []


def test_a_reading_left_past_the_unused_hours_is_not_paid_again_once_resent(
    first, owner, ai, database, application
):
    named = stored(first)
    read(first, named)
    by_hand(
        database,
        "UPDATE spreadsheet_readings SET created_at = now() - interval '30 hours'",
    )
    touched_hours_ago(database, 30)

    application.state.stored_uploads.sweep()
    StoredReadings(database, unlinked_hours=24).sweep()
    assert readings(database) == 1

    again = stored(first)
    assert again["id"] != named["id"]
    response = save(first, owner[0], again, sheet_id="RAB")

    assert response.status_code == 201, response.text
    assert len(ai.requests) == 1


# --- OE Historis --------------------------------------------------------------------


def test_an_oe_historis_is_saved_from_a_stored_upload_by_sheet_id(first, ai):
    named = stored(first)
    reading = read(first, named).json()

    response = first.post(
        HISTORICAL,
        json={"filename": "Arsip Fiktif.xlsx", "stored_file": named, "sheet_id": "RAB"},
    )

    assert response.status_code == 201, response.text
    document = response.json()
    assert (document["sha256"], document["sheet_name"]) == (sha(BOOK), "RAB")
    assert len(ai.requests) == 1
    assert reading["sheets"][0]["id"] == "RAB"
    original = first.get(f"{HISTORICAL}/{document['id']}/content")
    assert original.content == BOOK


def test_an_oe_historis_names_its_file_and_table_one_way_only(first, second):
    named = stored(first)
    table = read(first, named).json()["sheets"][0]

    for client, body, expected in (
        (first, {"stored_file": named}, (422, "INVALID_SHEET")),
        (first, {"sheet_id": "RAB"}, (422, "INVALID_SHEET")),
        (
            first,
            {"stored_file": named, "sheet": table, "sheet_id": "RAB"},
            (422, "INVALID_SHEET"),
        ),
        (
            second,
            {"stored_file": named, "sheet_id": "RAB"},
            (404, "STORED_FILE_NOT_FOUND"),
        ),
    ):
        response = client.post(HISTORICAL, json={"filename": "Arsip.xlsx", **body})
        assert (response.status_code, code(response)) == expected


# --- OE Workspace ---------------------------------------------------------------------


def test_selesaikan_oe_takes_the_written_xlsx_from_a_stored_upload(first):
    procurement = first.post("/api/procurements", json=PROCUREMENT).json()
    assert save_workspace(first, procurement["id"], TREE).status_code == 200
    written = xlsx("workspace langkah")
    named = stored(first, written, filename="OE-PRC-2026-001.xlsx")

    finished = first.post(
        workspace_path(procurement["id"], "/completion"),
        json={
            "expected_revision": 1,
            "tree": TREE,
            "prices": PRICES,
            "filename": "OE-PRC-2026-001.xlsx",
            "stored_file": named,
            "sheet": WRITTEN_SHEET,
        },
    )

    assert finished.status_code == 200, finished.text
    document_id = finished.json()["draft"]["document_id"]
    original = first.get(
        f"/api/procurements/{procurement['id']}/documents/{document_id}/content"
    )
    assert original.content == written


def test_selesaikan_oe_names_its_file_one_way_only(first):
    procurement = first.post("/api/procurements", json=PROCUREMENT).json()
    save_workspace(first, procurement["id"], TREE)

    response = first.post(
        workspace_path(procurement["id"], "/completion"),
        json={
            "expected_revision": 1,
            "tree": TREE,
            "prices": PRICES,
            "filename": "OE-PRC-2026-001.xlsx",
            "sheet": WRITTEN_SHEET,
        },
    )

    assert (response.status_code, code(response)) == (422, "INVALID_SHEET")


# --- Form A5 PDF ---------------------------------------------------------------------


def upload_pdf(client, owner, named, *, name="Form A5.pdf"):
    procurement_id, vendor_id = owner
    return client.post(
        f"/api/procurements/{procurement_id}/documents",
        params={"role": "FORM_A5", "vendor_id": vendor_id},
        content=json.dumps({"stored_file": named}),
        headers={
            "Content-Type": "application/json",
            "X-Document-Filename": name.replace(" ", "%20"),
        },
    )


def test_a_form_a5_is_uploaded_from_a_stored_upload(first, owner, provider):
    named = stored(first, PDF, kind="PDF", filename="A5.pdf")

    response = upload_pdf(first, owner, named)

    assert response.status_code == 201, response.text
    document = response.json()
    assert (document["sha256"], document["original_filename"]) == (
        sha(PDF),
        "Form A5.pdf",
    )
    assert document["extraction"]["status"] == "EXTRACTED"
    assert provider.calls == 1
    original = first.get(
        f"/api/procurements/{owner[0]}/documents/{document['id']}/content"
    )
    assert original.content == PDF


def test_the_drop_area_reads_a_form_a5_from_a_stored_upload(first, second):
    named = stored(first, PDF, kind="PDF", filename="A5.pdf")

    def extract(client, body: str):
        return client.post(
            "/api/form-a5/extractions",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Document-Filename": "A5.pdf",
            },
        )

    response = extract(first, json.dumps({"stored_file": named}))
    assert response.status_code == 200, response.text
    assert response.json()["sha256"] == hashlib.sha256(PDF).hexdigest()

    other = extract(second, json.dumps({"stored_file": named}))
    assert (other.status_code, code(other)) == (404, "STORED_FILE_NOT_FOUND")
    broken = extract(first, json.dumps({"stored_file": {"id": "x"}}))
    assert (broken.status_code, code(broken)) == (422, "INVALID_STORED_FILE")


def test_a_form_a5_upload_with_another_akuns_upload_keeps_nothing(first, second, owner):
    named = stored(first, PDF, kind="PDF", filename="A5.pdf")

    response = upload_pdf(second, owner, named)

    assert (response.status_code, code(response)) == (404, "STORED_FILE_NOT_FOUND")
    assert first.get(f"/api/procurements/{owner[0]}/documents").json()["items"] == []


# --- the file itself is not taken any more -------------------------------------------


def test_every_step_refuses_a_workbook_sent_as_content(first, owner):
    procurement = first.post("/api/procurements", json=PROCUREMENT).json()
    save_workspace(first, procurement["id"], TREE)
    named = stored(first)
    content = base64.b64encode(BOOK).decode()
    steps = {
        "/api/spreadsheet-readings": {"filename": "OE.xlsx", "role": "OE"},
        f"/api/procurements/{owner[0]}/spreadsheets": {
            "role": "OE",
            "filename": "OE.xlsx",
            "sheet_id": "RAB",
        },
        HISTORICAL: {"filename": "Arsip.xlsx", "sheet_id": "RAB"},
        workspace_path(procurement["id"], "/completion"): {
            "expected_revision": 1,
            "tree": TREE,
            "prices": PRICES,
            "filename": "OE-PRC-2026-001.xlsx",
            "sheet": WRITTEN_SHEET,
        },
    }

    for path, body in steps.items():
        alone = first.post(path, json={**body, "content": content})
        # Sent beside a stored upload too: the file is named, never sent.
        beside = first.post(
            path, json={**body, "content": content, "stored_file": named}
        )
        for response in (alone, beside):
            assert (response.status_code, code(response)) == (
                422,
                "STORED_FILE_REQUIRED",
            ), path
    # The stream answers the refusal as its one `error` message.
    with first.stream(
        "POST",
        "/api/spreadsheet-readings/stream",
        json={"filename": "OE.xlsx", "role": "OE", "content": content},
    ) as response:
        streamed = "".join(response.iter_text()).replace(" ", "")
    assert '"code":"STORED_FILE_REQUIRED"' in streamed


def test_a_workbook_too_large_for_a_named_body_is_refused_unread(first):
    content = "A" * (64 * 1024)

    response = first.post(
        "/api/spreadsheet-readings",
        json={"filename": "OE.xlsx", "content": content, "role": "OE"},
    )

    assert (response.status_code, code(response)) == (413, "DOCUMENT_TOO_LARGE")


def test_both_pdf_steps_refuse_the_raw_pdf(first, owner, provider):
    procurement_id, vendor_id = owner
    headers = {"Content-Type": "application/pdf", "X-Document-Filename": "A5.pdf"}

    upload = first.post(
        f"/api/procurements/{procurement_id}/documents",
        params={"role": "FORM_A5", "vendor_id": vendor_id},
        content=PDF,
        headers=headers,
    )
    extraction = first.post("/api/form-a5/extractions", content=PDF, headers=headers)

    for response in (upload, extraction):
        assert (response.status_code, code(response)) == (415, "STORED_FILE_REQUIRED")
    assert provider.calls == 0
    assert (
        first.get(f"/api/procurements/{procurement_id}/documents").json()["items"] == []
    )
