"""Stored uploads: a file sent in small parts, kept once by the server and
named by its SHA-256, against PostgreSQL and a local folder of originals.

Every workbook and PDF here is synthetic. Nothing reaches an AI.
"""

import asyncio
import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from app.core.config import Settings
from app.main import create_app
from app.modules.documents.application.uploads import NewUpload, StoredUploads
from app.modules.documents.infrastructure.original_files import LocalOriginalFiles
from app.modules.documents.infrastructure.tables import (
    StoredUploadPartRow,
    StoredUploadRow,
)
from app.modules.extraction.infrastructure.readings import StoredReadings
from app.modules.extraction.infrastructure.tables import SpreadsheetReadingRow
from app.modules.extraction.spreadsheet.stored import ReadingKey
from tests.test_spreadsheet_reading import RAB, row, sheet, workbook
from tests.test_spreadsheet_reading import text as cell
from tests.test_stored_documents import blank_pdf

HTTPS = "https://testserver"
PART = 1024
# Several parts of PART bytes, the last one shorter.
BOOK = workbook(
    RAB,
    sheet(
        "Catatan",
        *(
            row(
                r,
                cell(f"A{r}", f"Catatan fiktif {hashlib.sha256(bytes(r)).hexdigest()}"),
            )
            for r in range(1, 80)
        ),
    ),
)
PDF = blank_pdf(12, marker="Form A5 fiktif")


def sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def code(response) -> str:
    return response.json()["error"]["code"]


def pieces(content: bytes, size: int = PART) -> list[bytes]:
    return [content[at : at + size] for at in range(0, len(content), size)]


@pytest.fixture
def originals(tmp_path):
    return tmp_path / "originals"


@pytest.fixture
def make_app(database, originals, tmp_path):
    def build(**settings):
        return create_app(
            Settings(  # pyright: ignore[reportCallIssue]
                _env_file=None, upload_root=tmp_path / "runtime", **settings
            ),
            database=database,
            # A new instance per app: as two server processes, they share only
            # the folder and the database.
            original_files=LocalOriginalFiles(originals),
        )

    return build


@pytest.fixture
def open_client(make_app, session_for):
    clients = []

    def open_one(application=None, *, name="Dewi Evaluator", signed_in=True):
        client = TestClient(application or make_app(), base_url=HTTPS)
        client.__enter__()
        clients.append(client)
        if signed_in:
            session_for(client, name=name)
        return client

    yield open_one
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def first(open_client):
    return open_client()


def start(
    client,
    content: bytes,
    *,
    kind="SPREADSHEET",
    filename="OE Fiktif.xlsx",
    part_size=PART,
    **overrides,
):
    body = {
        "filename": filename,
        "byte_size": len(content),
        "sha256": sha(content),
        "kind": kind,
        "part_size": part_size,
        **overrides,
    }
    return client.post("/api/stored-files", json=body)


def put(client, upload_id: str, number: int, data: bytes):
    return client.put(
        f"/api/stored-files/{upload_id}/parts/{number}",
        content=data,
        headers={"Content-Type": "application/octet-stream"},
    )


def send(client, content: bytes, *, order=None, **options):
    """Starts an upload and sends every part it does not hold yet; the last
    answer."""
    started = start(client, content, **options)
    assert started.status_code == 200, started.text
    upload = started.json()
    parts = pieces(content, options.get("part_size", PART))
    numbers = order or range(1, len(parts) + 1)
    answer = started
    for number in numbers:
        if number not in upload["parts"]:
            answer = put(client, upload["id"], number, parts[number - 1])
    return answer


def stored_file(database, originals, upload_id: str) -> bytes:
    with database.transaction() as db:
        key = db.get(StoredUploadRow, upload_id).storage_key
    return LocalOriginalFiles(originals).get(key, 100 * 1024 * 1024)


def part_files(originals) -> list:
    return sorted(p.name for p in originals.rglob("part-*"))


def count(database, table) -> int:
    with database.transaction() as db:
        return db.scalar(select(func.count()).select_from(table))


def by_hand(database, statement: str, **values) -> None:
    with database.transaction() as db:
        db.execute(text(statement), values)


def touched_hours_ago(database, hours: float) -> None:
    by_hand(
        database,
        "UPDATE stored_uploads SET touched_at = now() - make_interval(hours => :h)",
        h=hours,
    )


# --- sending -------------------------------------------------------------------


def test_a_workbook_sent_in_parts_is_kept_whole(first, database, originals):
    started = start(first, BOOK)
    assert started.status_code == 200, started.text
    upload = started.json()
    count_of_parts = len(pieces(BOOK))
    assert count_of_parts > 3
    assert upload == {
        "id": upload["id"],
        "kind": "SPREADSHEET",
        "byte_size": len(BOOK),
        "sha256": sha(BOOK),
        "part_size": PART,
        "part_count": count_of_parts,
        "status": "RECEIVING",
        "parts": [],
    }

    for number, data in enumerate(pieces(BOOK), start=1):
        answer = put(first, upload["id"], number, data)
        assert answer.status_code == 200, answer.text

    assert answer.json()["status"] == "COMPLETE"
    assert answer.json()["parts"] == list(range(1, count_of_parts + 1))
    assert stored_file(database, originals, upload["id"]) == BOOK
    # The parts are gone once the file is whole.
    assert part_files(originals) == []
    assert count(database, StoredUploadPartRow) == 0
    assert first.get(f"/api/stored-files/{upload['id']}").json()["status"] == "COMPLETE"


def test_each_answer_names_the_parts_held(first):
    upload = start(first, BOOK).json()
    parts = pieces(BOOK)

    assert put(first, upload["id"], 2, parts[1]).json()["parts"] == [2]
    assert put(first, upload["id"], 1, parts[0]).json()["parts"] == [1, 2]
    assert first.get(f"/api/stored-files/{upload['id']}").json()["parts"] == [1, 2]


def test_parts_sent_out_of_order_make_the_same_file(first, database, originals):
    count_of_parts = len(pieces(BOOK))

    answer = send(first, BOOK, order=reversed(range(1, count_of_parts + 1)))

    assert answer.json()["status"] == "COMPLETE"
    assert stored_file(database, originals, answer.json()["id"]) == BOOK


def test_a_part_sent_again_is_taken_once(first):
    upload = start(first, BOOK).json()
    parts = pieces(BOOK)

    assert put(first, upload["id"], 1, parts[0]).status_code == 200
    again = put(first, upload["id"], 1, parts[0])

    assert again.status_code == 200
    assert again.json()["parts"] == [1]


def test_the_last_part_sent_again_after_the_file_is_whole_answers_complete(first):
    parts = pieces(BOOK)
    done = send(first, BOOK)

    again = put(first, done.json()["id"], len(parts), parts[-1])

    assert again.status_code == 200
    assert again.json() == done.json()


def test_an_interrupted_upload_goes_on_from_the_parts_held(first, database, originals):
    parts = pieces(BOOK)
    upload = start(first, BOOK).json()
    for number in (1, 2, 4):
        put(first, upload["id"], number, parts[number - 1])

    again = start(first, BOOK)

    assert again.status_code == 200
    assert again.json()["id"] == upload["id"]
    assert again.json()["status"] == "RECEIVING"
    assert again.json()["parts"] == [1, 2, 4]
    answer = send(first, BOOK)
    assert answer.json()["status"] == "COMPLETE"
    assert stored_file(database, originals, upload["id"]) == BOOK


def test_a_file_the_akun_already_holds_whole_is_not_sent_again(first):
    done = send(first, BOOK)

    again = start(first, BOOK, filename="Nama Lain.xlsx")

    assert again.status_code == 200
    assert again.json() == done.json()


def test_a_missing_part_leaves_the_upload_receiving(first):
    parts = pieces(BOOK)
    upload = start(first, BOOK).json()
    for number in range(1, len(parts)):
        answer = put(first, upload["id"], number, parts[number - 1])

    assert answer.json()["status"] == "RECEIVING"
    assert len(parts) not in answer.json()["parts"]


def test_a_pdf_is_kept_as_sent(first, database, originals):
    answer = send(first, PDF, kind="PDF", filename="Form A5.pdf")

    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "COMPLETE"
    assert stored_file(database, originals, answer.json()["id"]) == PDF


def test_a_file_smaller_than_one_part_is_one_part(first):
    answer = send(first, PDF, kind="PDF", filename="Form A5.pdf", part_size=1 << 20)

    assert answer.json()["part_count"] == 1
    assert answer.json()["status"] == "COMPLETE"


# --- what is refused ----------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "limit_setting", "filename"),
    [
        ("SPREADSHEET", "max_spreadsheet_bytes", "OE Fiktif.xlsx"),
        ("PDF", "max_upload_bytes", "Form A5.pdf"),
    ],
)
def test_a_file_over_its_limit_is_refused_when_announced(
    open_client, make_app, kind, limit_setting, filename
):
    client = open_client(make_app(**{limit_setting: 4096}))

    refused = start(
        client, b"x", kind=kind, filename=filename, byte_size=4097, sha256="a" * 64
    )

    assert refused.status_code == 413
    assert code(refused) == "DOCUMENT_TOO_LARGE"


def test_the_spreadsheet_limit_is_50_mib_and_the_pdf_limit_10_mib(first):
    over_spreadsheet = start(first, b"x", byte_size=50 * 1024 * 1024 + 1)
    at_spreadsheet = start(first, b"x", byte_size=50 * 1024 * 1024, part_size=1 << 20)
    over_pdf = start(
        first, b"x", kind="PDF", filename="A5.pdf", byte_size=10 * 1024 * 1024 + 1
    )

    assert code(over_spreadsheet) == "DOCUMENT_TOO_LARGE"
    assert at_spreadsheet.status_code == 200
    assert code(over_pdf) == "DOCUMENT_TOO_LARGE"


def test_a_part_longer_than_its_share_is_refused(first, originals):
    upload = start(first, BOOK).json()
    parts = pieces(BOOK)

    longer = put(first, upload["id"], 1, parts[0] + b"x")
    last_longer = put(first, upload["id"], len(parts), parts[-1] + b"x")

    assert (longer.status_code, code(longer)) == (413, "DOCUMENT_TOO_LARGE")
    assert (last_longer.status_code, code(last_longer)) == (413, "DOCUMENT_TOO_LARGE")
    assert part_files(originals) == []


def test_a_part_shorter_than_its_share_is_refused(first):
    upload = start(first, BOOK).json()

    shorter = put(first, upload["id"], 1, pieces(BOOK)[0][:-1])

    assert (shorter.status_code, code(shorter)) == (422, "INVALID_UPLOAD_PART")


@pytest.mark.parametrize("number", [0, 99])
def test_a_part_beyond_the_announced_size_is_refused(first, number):
    upload = start(first, BOOK).json()

    refused = put(first, upload["id"], number, b"x")

    assert (refused.status_code, code(refused)) == (422, "INVALID_UPLOAD_PART")


def test_a_file_unlike_its_sha256_is_refused_and_not_kept(first, database, originals):
    other = workbook(RAB)
    parts = pieces(BOOK)
    upload = start(first, BOOK, sha256=sha(other)).json()
    for number in range(1, len(parts)):
        put(first, upload["id"], number, parts[number - 1])

    refused = put(first, upload["id"], len(parts), parts[-1])

    assert (refused.status_code, code(refused)) == (422, "UPLOAD_MISMATCH")
    assert part_files(originals) == []
    assert count(database, StoredUploadPartRow) == 0
    # Sent again, the last part hears the same refusal.
    again = put(first, upload["id"], len(parts), parts[-1])
    assert (again.status_code, code(again)) == (422, "UPLOAD_MISMATCH")
    # The same file announced again starts over.
    fresh = start(first, BOOK, sha256=sha(other))
    assert fresh.json()["id"] != upload["id"]
    assert fresh.json()["parts"] == []


@pytest.mark.parametrize(
    ("kind", "filename", "content", "status", "expected"),
    [
        (
            "SPREADSHEET",
            "OE.xlsx",
            b"%PDF-1.7 bukan workbook",
            415,
            "DOCUMENT_TYPE_MISMATCH",
        ),
        (
            "SPREADSHEET",
            "OE.xlsx",
            b"PK\x03\x04 rusak" * 200,
            422,
            "DOCUMENT_UNREADABLE",
        ),
        ("PDF", "A5.pdf", BOOK, 415, "DOCUMENT_TYPE_MISMATCH"),
        ("PDF", "A5.pdf", b"%PDF-1.7 rusak" * 200, 422, "DOCUMENT_UNREADABLE"),
    ],
)
def test_the_whole_file_goes_through_the_checks_of_its_upload(
    first, originals, kind, filename, content, status, expected
):
    refused = send(first, content, kind=kind, filename=filename)

    assert (refused.status_code, code(refused)) == (status, expected)
    assert list(originals.rglob("original.*")) == []


@pytest.mark.parametrize(
    ("kind", "filename", "status", "expected"),
    [
        ("SPREADSHEET", "OE.pdf", 415, "UNSUPPORTED_DOCUMENT"),
        ("SPREADSHEET", "OE.csv", 415, "UNSUPPORTED_DOCUMENT"),
        ("PDF", "A5.xlsx", 415, "UNSUPPORTED_DOCUMENT"),
        ("SPREADSHEET", "folder/OE.xlsx", 422, "INVALID_DOCUMENT_FILENAME"),
        ("SPREADSHEET", "  ", 422, "INVALID_DOCUMENT_FILENAME"),
    ],
)
def test_a_name_its_kind_does_not_take_is_refused_at_the_start(
    first, kind, filename, status, expected
):
    refused = start(first, BOOK, kind=kind, filename=filename)

    assert (refused.status_code, code(refused)) == (status, expected)


@pytest.mark.parametrize(
    "overrides",
    [
        {"byte_size": 0},
        {"sha256": "z" * 64},
        {"kind": "OTHER"},
        {"part_size": 1023},
        {"part_size": 8 * 1024 * 1024 + 1},
        # More than 1024 parts.
        {"byte_size": 1025 * 1024, "part_size": 1024},
    ],
)
def test_a_start_out_of_shape_is_refused(first, overrides):
    refused = start(first, BOOK, **overrides)

    assert refused.status_code == 422


def test_an_xls_named_xlsx_is_kept_as_what_it_is(first, database):
    from tests.test_spreadsheet_reading import RAB_XLS
    from tests.xls_builder import make_xls

    content = make_xls(RAB_XLS)
    answer = send(first, content, filename="OE.xlsx")

    assert answer.json()["status"] == "COMPLETE"
    with database.transaction() as db:
        row = db.get(StoredUploadRow, answer.json()["id"])
        assert (row.extension, row.content_type) == ("xls", "application/vnd.ms-excel")
        assert row.storage_key.endswith("/original.xls")


# --- who may name it ------------------------------------------------------------


def test_another_akun_cannot_see_or_send_to_an_upload(open_client, first):
    upload = start(first, BOOK).json()
    other = open_client(name="Raka Evaluator")

    assert other.get(f"/api/stored-files/{upload['id']}").status_code == 404
    refused = put(other, upload["id"], 1, pieces(BOOK)[0])
    assert (refused.status_code, code(refused)) == (404, "RESOURCE_NOT_FOUND")


def test_another_akun_sends_the_same_file_itself(open_client, first):
    done = send(first, BOOK)
    other = open_client(name="Raka Evaluator")

    started = start(other, BOOK)

    assert started.json()["id"] != done.json()["id"]
    assert started.json()["status"] == "RECEIVING"


def test_an_upload_needs_a_session(open_client):
    client = open_client(signed_in=False)

    assert start(client, BOOK).status_code == 401


def test_an_unknown_upload_is_not_found(first):
    missing = first.get("/api/stored-files/0b8f6c1e-4b8a-4c55-9a3e-2f8b7f2f1a10")

    assert (missing.status_code, code(missing)) == (404, "RESOURCE_NOT_FOUND")


# --- two server processes -------------------------------------------------------


def test_two_server_processes_share_one_upload(open_client, make_app, session_for):
    one, two = make_app(), make_app()
    to_one = TestClient(one, base_url=HTTPS)
    to_two = TestClient(two, base_url=HTTPS)
    with to_one, to_two:
        session_for(to_one)
        # The same Akun, its session cookie used on the other process.
        to_two.cookies = to_one.cookies
        parts = pieces(BOOK)
        upload = start(to_one, BOOK).json()

        for number, data in enumerate(parts, start=1):
            put(to_one if number % 2 else to_two, upload["id"], number, data)

        assert to_one.get(f"/api/stored-files/{upload['id']}").json()["status"] == (
            "COMPLETE"
        )
        assert start(to_two, BOOK).json()["status"] == "COMPLETE"


def uploads_of(database, originals) -> StoredUploads:
    """The upload service of one server process."""
    return StoredUploads(
        database,
        LocalOriginalFiles(originals),
        unused_hours=24,
        spreadsheet_bytes=50 * 1024 * 1024,
        pdf_bytes=10 * 1024 * 1024,
    )


def test_parts_sent_at_once_to_two_processes_join_once(
    first, session_for, database, originals, caplog
):
    caplog.set_level(logging.INFO, logger="app.documents.uploads")
    account = session_for(first, name="Dewi Evaluator")
    processes = [uploads_of(database, originals), uploads_of(database, originals)]
    upload = processes[0].start(
        account, NewUpload("SPREADSHEET", "xlsx", len(BOOK), sha(BOOK), PART)
    )
    parts = pieces(BOOK)
    # Every part twice, each time through another process, all at once.
    sends = [
        (processes[(number + again) % 2], number)
        for again in (0, 1)
        for number in range(1, len(parts) + 1)
    ]

    with ThreadPoolExecutor(len(sends)) as senders:
        answers = list(
            senders.map(
                lambda send: send[0].put_part(
                    account, upload.id, send[1], parts[send[1] - 1]
                ),
                sends,
            )
        )

    assert any(answer.status == "COMPLETE" for answer in answers)
    assert stored_file(database, originals, str(upload.id)) == BOOK
    assert part_files(originals) == []
    joined = [r for r in caplog.records if "STORED_UPLOAD_COMPLETE" in r.getMessage()]
    assert len(joined) == 1


# --- what is kept, and for how long -------------------------------------------------


def test_unused_uploads_and_unfinished_parts_are_deleted_after_the_set_hours(
    open_client, make_app, first, database, originals
):
    done = send(first, BOOK).json()
    parts = pieces(PDF)
    unfinished = start(first, PDF, kind="PDF", filename="A5.pdf").json()
    put(first, unfinished["id"], 1, parts[0])
    touched_hours_ago(database, 3)
    recent = send(first, workbook(RAB)).json()

    # The server sweeps when it starts.
    restarted = open_client(make_app(stored_upload_unused_hours=2))

    assert restarted.get(f"/api/stored-files/{done['id']}").status_code == 404
    assert restarted.get(f"/api/stored-files/{unfinished['id']}").status_code == 404
    assert first.get(f"/api/stored-files/{recent['id']}").json()["status"] == "COMPLETE"
    assert part_files(originals) == []
    kept = [p.parent.name for p in originals.rglob("original.*")]
    assert kept == [recent["id"]]


def test_an_upload_used_again_is_kept_longer(open_client, make_app, first, database):
    done = send(first, BOOK).json()
    touched_hours_ago(database, 3)

    assert start(first, BOOK).json()["status"] == "COMPLETE"
    open_client(make_app(stored_upload_unused_hours=2))

    assert first.get(f"/api/stored-files/{done['id']}").status_code == 200


def test_the_running_server_sweeps_again_every_period(first, database, originals):
    send(first, BOOK)
    uploads = uploads_of(database, originals)
    uploads.unused_hours = 2

    async def run():
        async with uploads.sweeping(every=0.05):
            # Old only after the sweep the start made.
            touched_hours_ago(database, 3)
            for _ in range(200):
                if count(database, StoredUploadRow) == 0:
                    break
                await asyncio.sleep(0.01)

    asyncio.run(run())

    assert count(database, StoredUploadRow) == 0
    assert list(originals.rglob("original.*")) == []


def keep_reading(database, content: bytes) -> None:
    StoredReadings(database, unlinked_hours=24).keep(
        ReadingKey(sha(content), "fake-structure-1", 1), {"answer": "fiktif"}
    )


def test_a_whole_upload_holds_the_reading_of_its_file(first, database):
    send(first, BOOK)
    keep_reading(database, BOOK)
    by_hand(
        database,
        "UPDATE spreadsheet_readings SET created_at = now() - interval '3 hours'",
    )

    StoredReadings(database, unlinked_hours=2).sweep()

    assert count(database, SpreadsheetReadingRow) == 1


def test_an_unfinished_upload_does_not_hold_a_reading(first, database):
    upload = start(first, BOOK).json()
    put(first, upload["id"], 1, pieces(BOOK)[0])
    keep_reading(database, BOOK)
    by_hand(
        database,
        "UPDATE spreadsheet_readings SET created_at = now() - interval '3 hours'",
    )

    StoredReadings(database, unlinked_hours=2).sweep()

    assert count(database, SpreadsheetReadingRow) == 0


def reading_age_hours(database) -> float:
    with database.transaction() as db:
        return db.scalar(
            select(
                func.extract("epoch", func.now() - SpreadsheetReadingRow.created_at)
                / 3600
            )
        )


def test_a_whole_upload_deleted_leaves_its_reading_its_own_hours_from_then(
    first, database
):
    send(first, BOOK)
    keep_reading(database, BOOK)
    by_hand(
        database,
        "UPDATE spreadsheet_readings SET created_at = now() - interval '30 hours'",
    )

    by_hand(database, "DELETE FROM stored_uploads")

    # Its hours start again when the last upload holding it goes.
    assert count(database, SpreadsheetReadingRow) == 1
    assert reading_age_hours(database) < 0.1
    StoredReadings(database, unlinked_hours=24).sweep()
    assert count(database, SpreadsheetReadingRow) == 1
    by_hand(
        database,
        "UPDATE spreadsheet_readings SET created_at = now() - interval '25 hours'",
    )
    StoredReadings(database, unlinked_hours=24).sweep()
    assert count(database, SpreadsheetReadingRow) == 0


def test_a_reading_another_whole_upload_holds_is_not_restarted(first, database):
    send(first, BOOK)
    keep_reading(database, BOOK)
    by_hand(
        database,
        "UPDATE spreadsheet_readings SET created_at = now() - interval '30 hours'",
    )
    # Another Akun's whole upload of the same file still holds it.
    by_hand(
        database,
        "INSERT INTO stored_uploads (id, account_id, kind, status, byte_size, sha256,"
        " part_size, part_count, extension, content_type, storage_key)"
        " SELECT gen_random_uuid(), account_id, kind, status, byte_size, sha256,"
        " part_size, part_count, extension, content_type, storage_key || '.2'"
        " FROM stored_uploads",
    )

    by_hand(
        database,
        "DELETE FROM stored_uploads WHERE storage_key NOT LIKE '%.2'",
    )

    assert reading_age_hours(database) > 29


def test_an_unfinished_upload_deleted_leaves_the_reading_to_its_own_hours(
    first, database
):
    upload = start(first, BOOK).json()
    put(first, upload["id"], 1, pieces(BOOK)[0])
    keep_reading(database, BOOK)

    by_hand(database, "DELETE FROM stored_uploads")

    assert count(database, SpreadsheetReadingRow) == 1


def test_stored_uploads_truncated_leave_every_reading_to_its_own_hours(first, database):
    send(first, BOOK)
    keep_reading(database, BOOK)

    by_hand(database, "TRUNCATE stored_uploads CASCADE")

    assert count(database, SpreadsheetReadingRow) == 1


# --- logs -------------------------------------------------------------


def test_logs_carry_neither_the_file_nor_its_name(first, caplog):
    caplog.set_level(logging.DEBUG)
    name = "Rahasia Proyek Fiktif.xlsx"

    send(first, BOOK, filename=name)
    send(first, BOOK, filename=name, sha256="b" * 64)

    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "STORED_UPLOAD_COMPLETE" in logged
    assert "UPLOAD_MISMATCH" in logged
    assert "Rahasia" not in logged
    assert "Catatan fiktif" not in logged
