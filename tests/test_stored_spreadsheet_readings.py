# ruff: noqa: F811  (the fixtures imported from test_spreadsheet_reading)
"""Readings kept on the server: the same file is never read by the AI twice,
and what is kept goes with the documents that hold that file.

Every workbook is built here with invented figures; a fake AI answers its
structure and counts how often it was asked. Nothing here reaches Gemini.
"""

import asyncio
import hashlib

from sqlalchemy import func, select, text

from app.core.config import Settings
from app.modules.documents.contracts import DocumentRole
from app.modules.extraction.infrastructure.readings import StoredReadings
from app.modules.extraction.infrastructure.tables import SpreadsheetReadingRow
from app.modules.extraction.selection import build_spreadsheet_reader
from app.modules.extraction.spreadsheet import SpreadsheetReader
from app.modules.extraction.spreadsheet.stored import ReadingKey
from tests.stored_files import post_workbook
from tests.test_discard_upload import discard
from tests.test_spreadsheet_documents import upload
from tests.test_spreadsheet_reading import (  # noqa: F401  (fixtures)
    ANSWER,
    LONG,
    LONG_LINES,
    RAB,
    FakeAI,
    by_rows,
    parts_of,
    row,
    sheet,
    start,
    workbook,
)
from tests.test_spreadsheet_reading import read as read_named
from tests.test_spreadsheet_reading import text as cell
from tests.test_stored_documents import PROCUREMENT


def let_go(client) -> None:
    """The browser's stored uploads go, as after their unused hours: a
    TRUNCATE leaves each reading to its own hours as it stands (§22.7). So
    here only documents, OE Historis and Drive files hold readings."""
    with client.app.state.database.transaction() as session:
        session.execute(text("TRUNCATE stored_uploads CASCADE"))


def read(client, content: bytes, **options):
    """Reads `content` as the browser does (stored, then named), then lets
    the stored upload go."""
    response = read_named(client, content, **options)
    let_go(client)
    return response


def another_file(marker: str) -> bytes:
    """The OE of RAB with one more sheet, so the file differs."""
    return workbook(RAB, sheet("Catatan", row(1, cell("A1", marker))))


def reader(ai, store, *, version: int = 1, asked_with: str = "") -> SpreadsheetReader:
    return SpreadsheetReader(
        ai,
        external_allowed=True,
        max_bytes=10 * 1024 * 1024,
        store=store,
        version=version,
        asked_with=asked_with,
    )


def stored(database, hours: float = 24) -> StoredReadings:
    return StoredReadings(database, unlinked_hours=hours)


class FailingStore:
    """A store whose database fails; the error text quotes the document."""

    def find(self, key):
        raise RuntimeError("Mobilisasi alat 1500000")

    def keep(self, key, answer):
        raise RuntimeError("Mobilisasi alat 1500000")


class HeldAI(FakeAI):
    """Answers only once the test lets it."""

    def __init__(self, answer):
        super().__init__(answer)
        self.asked = 0
        self.release = asyncio.Event()

    async def generate(self, request):
        self.asked += 1
        await self.release.wait()
        return await super().generate(request)


async def until(condition, seconds: float = 2.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)


def kept(database) -> int:
    """Readings left in the database, whatever their key."""
    with database.transaction() as session:
        return session.scalar(select(func.count()).select_from(SpreadsheetReadingRow))


def by_hand(database, *statements: str, **ids) -> None:
    """Runs SQL outside the app, as Pertamina data is deleted by hand."""
    with database.transaction() as session:
        for statement in statements:
            session.execute(text(statement), ids)


def delete_procurement(database, procurement_id: str) -> None:
    documents = "SELECT id FROM documents WHERE procurement_id = :id"
    by_hand(
        database,
        f"DELETE FROM spreadsheet_reviews WHERE document_id IN ({documents})",
        f"DELETE FROM extraction_candidates WHERE document_id IN ({documents})",
        "DELETE FROM documents WHERE procurement_id = :id",
        "DELETE FROM activities WHERE procurement_id = :id",
        "DELETE FROM procurements WHERE id = :id",
        id=procurement_id,
    )


def oe_of_new_procurement(client, content: bytes) -> dict:
    """Reads `content` and uploads it as the OE of a new Pengadaan, with the
    table read, as the review does."""
    procurement = client.post("/api/procurements", json=PROCUREMENT).json()
    sheet = read(client, content).json()["sheets"][0]
    response = upload(client, procurement["id"], sheet=sheet, content=content)
    assert response.status_code == 201, response.text
    let_go(client)
    return response.json()


def test_the_same_file_read_twice_asks_the_ai_once(start):
    client, ai = start(ANSWER)
    content = workbook(RAB)

    first = read(client, content)
    second = read(client, content, filename="Salinan OE.xlsx")

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert len(ai.requests) == 1
    assert second.json() == first.json()


def test_another_model_reads_the_file_again(start):
    content = workbook(RAB)
    first, flash = start(ANSWER, model="fake-structure-1")
    assert read(first, content).status_code == 200

    second, pro = start(ANSWER, model="fake-structure-2")
    response = read(second, content)
    again = read(second, content)

    assert response.status_code == 200, response.text
    assert again.status_code == 200, again.text
    assert (len(flash.requests), len(pro.requests)) == (1, 1)


def test_a_kept_reading_is_warned_for_where_the_file_is_put_this_time(start):
    client, ai = start(ANSWER)
    content = workbook(RAB)
    assert read(client, content, role="OE").json()["sheets"][0]["warnings"] == []

    response = read(client, content, role="VENDOR_BID")

    assert response.status_code == 200, response.text
    assert response.json()["sheets"][0]["warnings"] == [
        "Berkas ini tampak seperti OE, bukan Rincian Penawaran."
    ]
    assert len(ai.requests) == 1


def test_a_kept_reading_is_logged_without_content(start, caplog):
    client, _ = start(ANSWER)
    content = workbook(RAB)
    read(client, content, filename="OE Rahasia.xlsx")
    caplog.clear()

    with caplog.at_level("INFO", logger="app.extraction"):
        response = read(client, content, filename="OE Rahasia.xlsx")

    assert response.status_code == 200, response.text
    (line,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("SPREADSHEET")
    ]
    assert line.startswith(
        "SPREADSHEET_READ_STORED provider=fake model=fake-structure-1 "
        "reader_version=4 seconds="
    )
    for content_text in ("Rahasia", "Mobilisasi", "1500000", "RAB"):
        assert content_text not in caplog.text


def test_a_long_workbook_read_in_parts_is_kept_whole_and_not_sent_again(
    start, database
):
    client, ai = start(by_rows(LONG_LINES), spreadsheet_part_rows=4)
    content = workbook(LONG)
    first = read(client, content)
    assert first.status_code == 200, first.text
    # The first request and two parts.
    assert len(ai.requests) == 3 and len(parts_of(ai)) == 2

    again = read(client, content)

    assert again.status_code == 200, again.text
    assert len(ai.requests) == 3
    assert again.json() == first.json()
    # One answer, joined from every part: each row once, in sheet order.
    with database.transaction() as session:
        (answer,) = session.scalars(select(SpreadsheetReadingRow.answer)).all()
    (table,) = answer["tables"]
    assert table["rows"].split("\n") == list(LONG_LINES.values())


def test_a_discarded_document_takes_its_reading_with_it(start, database):
    client, ai = start(ANSWER)
    content = workbook(RAB)
    document = oe_of_new_procurement(client, content)
    assert kept(database) == 1

    assert discard(client, document).status_code == 204

    assert kept(database) == 0
    assert read(client, content).status_code == 200
    assert len(ai.requests) == 2


def test_a_file_another_document_still_holds_keeps_its_reading(start, database):
    client, ai = start(ANSWER)
    content = workbook(RAB)
    first = oe_of_new_procurement(client, content)
    second = oe_of_new_procurement(client, content)

    assert discard(client, first).status_code == 204
    assert kept(database) == 1
    assert discard(client, second).status_code == 204

    assert kept(database) == 0
    assert len(ai.requests) == 1


def test_a_procurement_deleted_by_hand_takes_the_readings_of_its_files(start, database):
    client, ai = start(ANSWER)
    content = workbook(RAB)
    document = oe_of_new_procurement(client, content)

    delete_procurement(database, document["procurement_id"])

    assert kept(database) == 0
    read(client, content)
    assert len(ai.requests) == 2


def test_an_oe_historis_deleted_by_hand_takes_its_reading(start, database):
    client, _ = start(ANSWER)
    content = workbook(RAB)
    sheet = read(client, content).json()["sheets"][0]
    response = post_workbook(
        client,
        "/api/bank/historical-documents",
        {"filename": "OE Historis.xlsx", "sheet": sheet},
        content=content,
    )
    assert response.status_code == 201, response.text
    let_go(client)

    by_hand(
        database,
        "DELETE FROM historical_oe_documents WHERE id = :id",
        id=response.json()["id"],
    )

    assert kept(database) == 0


def held_by_a_drive_file(database, content: bytes) -> None:
    """A file of OE Historis that a folder check downloaded and kept."""
    by_hand(
        database,
        "INSERT INTO drive_checks (id, status, read_count, total_count, "
        "created_by_account_id, created_by_name) "
        "SELECT gen_random_uuid(), 'READY', 1, 1, id, name FROM accounts LIMIT 1",
        "INSERT INTO drive_files (id, check_id, drive_file_id, version, name, "
        "extension, content_type, byte_size, sha256, storage_key) "
        "SELECT gen_random_uuid(), id, 'drive-1', '1', 'OE.xlsx', 'xlsx', "
        "'application/octet-stream', :size, :sha256, 'drive/uji/OE.xlsx' "
        "FROM drive_checks",
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
    )


def made_hours_ago(database, content: bytes, hours: int) -> None:
    by_hand(
        database,
        "UPDATE spreadsheet_readings SET created_at = now() - make_interval("
        "hours => :hours) WHERE sha256 = :sha256",
        hours=hours,
        sha256=hashlib.sha256(content).hexdigest(),
    )


def test_a_reading_no_file_holds_is_deleted_once_the_set_hours_pass(start, database):
    client, _ = start(ANSWER)
    old, new = another_file("lama"), another_file("baru")
    in_document, in_drive = another_file("dokumen"), another_file("drive")
    for content in (old, new, in_drive):
        assert read(client, content).status_code == 200
    oe_of_new_procurement(client, in_document)
    held_by_a_drive_file(database, in_drive)
    for content in (old, in_document, in_drive):
        made_hours_ago(database, content, 3)
    made_hours_ago(database, new, 1)

    # The server sweeps when it starts.
    restarted, again = start(ANSWER, spreadsheet_unlinked_reading_hours=2)

    assert kept(database) == 3
    for content in (old, new, in_document, in_drive):
        assert read(restarted, content).status_code == 200
    assert len(again.requests) == 1


def test_a_drive_file_deleted_by_hand_takes_its_reading(start, database):
    client, _ = start(ANSWER)
    content = workbook(RAB)
    assert read(client, content).status_code == 200
    held_by_a_drive_file(database, content)

    by_hand(database, "DELETE FROM drive_files")

    assert kept(database) == 0


def test_documents_truncated_by_hand_take_every_reading_no_file_holds(start, database):
    client, _ = start(ANSWER)
    in_document, in_drive = another_file("dokumen"), another_file("drive")
    oe_of_new_procurement(client, in_document)
    assert read(client, in_drive).status_code == 200
    held_by_a_drive_file(database, in_drive)

    by_hand(database, "TRUNCATE documents CASCADE")

    assert kept(database) == 1
    read(client, in_drive)
    read(client, in_document)


def test_the_running_server_sweeps_again_every_period(database):
    readings = stored(database, hours=2)
    content = workbook(RAB)
    readings.keep(
        ReadingKey(hashlib.sha256(content).hexdigest(), "fake-structure-1", 1), ANSWER
    )

    async def run():
        async with readings.sweeping(every=0.05):
            # Old only after the sweep the start made.
            made_hours_ago(database, content, 3)
            await until(lambda: kept(database) == 0)

    asyncio.run(run())

    assert kept(database) == 0


# --- the reader itself ----------------------------------------------------------


def test_another_reader_version_reads_the_file_again(database):
    ai = FakeAI(ANSWER)
    content = workbook(RAB)

    for version in (1, 1, 2, 2):
        reading = asyncio.run(
            reader(ai, stored(database), version=version).read(
                content, "OE.xlsx", DocumentRole.OE
            )
        )
        assert reading.sheet_id == "RAB"

    assert len(ai.requests) == 2


def test_two_readings_of_one_file_at_once_ask_the_ai_once(database):
    ai = HeldAI(ANSWER)
    shared = reader(ai, stored(database))
    content = workbook(RAB)

    async def read_twice():
        first = asyncio.create_task(shared.read(content, "OE.xlsx", DocumentRole.OE))
        await until(lambda: ai.asked == 1)
        second = asyncio.create_task(
            shared.read(content, "OE.xlsx", DocumentRole.VENDOR_BID)
        )
        # Time for the second reading to ask too, if it would.
        await until(lambda: ai.asked > 1, seconds=0.5)
        ai.release.set()
        return await first, await second

    as_oe, as_bid = asyncio.run(read_twice())

    assert ai.asked == 1
    assert as_oe.sheets[0]["warnings"] == []
    assert as_bid.sheets[0]["warnings"] == [
        "Berkas ini tampak seperti OE, bukan Rincian Penawaran."
    ]
    assert kept(database) == 1


def test_a_kept_answer_that_no_longer_passes_the_checks_is_read_again(database):
    content = workbook(RAB)
    store = stored(database)
    # Kept by an older reader that let a sheet the file does not have through.
    store.keep(
        ReadingKey(hashlib.sha256(content).hexdigest(), "fake-structure-1", 1),
        {**ANSWER, "tables": [{**ANSWER["tables"][0], "sheet": "Lama"}]},
    )
    ai = FakeAI(ANSWER)

    for _ in range(2):
        reading = asyncio.run(
            reader(ai, store).read(content, "OE.xlsx", DocumentRole.OE)
        )
        assert reading.sheet_id == "RAB"

    assert len(ai.requests) == 1


def test_another_thinking_level_reads_the_file_again(database):
    ai = FakeAI(ANSWER)
    content = workbook(RAB)

    for level in ("low", "low", "medium"):
        reading = asyncio.run(
            reader(ai, stored(database), asked_with=level).read(
                content, "OE.xlsx", DocumentRole.OE
            )
        )
        assert reading.sheet_id == "RAB"

    assert len(ai.requests) == 2


def test_the_thinking_level_setting_is_part_of_what_answers_were_asked_with():
    chosen = build_spreadsheet_reader(
        Settings(_env_file=None, spreadsheet_thinking_level="medium")  # pyright: ignore[reportCallIssue]
    )

    assert (chosen.client.model, chosen.asked_with) == ("gemini-3.8-flash", "medium")


def test_a_failing_store_neither_stops_the_reading_nor_loses_it(caplog):
    ai = FakeAI(ANSWER)

    with caplog.at_level("INFO", logger="app.extraction"):
        reading = asyncio.run(
            reader(ai, FailingStore()).read(workbook(RAB), "OE.xlsx", DocumentRole.OE)
        )

    assert reading.sheet_id == "RAB"
    assert len(ai.requests) == 1
    assert [m for r in caplog.records if "STORE" in (m := r.getMessage())] == [
        "SPREADSHEET_READING_STORE_FAILED step=find type=RuntimeError",
        "SPREADSHEET_READING_STORE_FAILED step=keep type=RuntimeError",
    ]
    assert "Mobilisasi" not in caplog.text
