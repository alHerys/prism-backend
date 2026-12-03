"""The spreadsheet reader's answers, kept in PostgreSQL (`spreadsheet_readings`).

A reading goes with the files that hold it (tables.py). One that no file holds
is swept once it is older than the setting: when the server starts, then
every hour while it runs (`sweeping`).
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, exists, func, or_
from sqlalchemy.dialects.postgresql import insert

from app.core.database import Database, DatabaseNotConfigured
from app.modules.bank_data_oe.infrastructure.tables import HistoricalOERow
from app.modules.documents.infrastructure.tables import DocumentRow
from app.modules.drive.infrastructure.tables import DriveFileRow

from ..spreadsheet.stored import ReadingKey
from .tables import SpreadsheetReadingRow

logger = logging.getLogger("app.extraction.spreadsheet")

SWEEP_SECONDS = 3600
# What holds a file a reading can be of; the trigger of migration 0013 names
# the same tables.
HOLDERS = (DocumentRow, HistoricalOERow, DriveFileRow)


class StoredReadings:
    def __init__(self, database: Database, *, unlinked_hours: float):
        self.database = database
        self.unlinked_hours = unlinked_hours

    @asynccontextmanager
    async def sweeping(self, every: float = SWEEP_SECONDS) -> AsyncIterator[None]:
        """Sweeps now, then after each `every` seconds while open. Leaving waits
        for a sweep under way, so none outlives the server."""
        await asyncio.to_thread(self.sweep)
        stop = asyncio.Event()
        task = asyncio.create_task(self._sweep_every(stop, every))
        try:
            yield
        finally:
            stop.set()
            await task

    def find(self, key: ReadingKey) -> Any | None:
        with self.database.transaction() as db:
            row = db.get(
                SpreadsheetReadingRow, (key.sha256, key.model, key.reader_version)
            )
            return None if row is None else row.answer

    def keep(self, key: ReadingKey, answer: Any) -> None:
        kept = insert(SpreadsheetReadingRow).values(
            sha256=key.sha256,
            model=key.model,
            reader_version=key.reader_version,
            answer=answer,
        )
        with self.database.transaction() as db:
            db.execute(
                kept.on_conflict_do_update(
                    index_elements=["sha256", "model", "reader_version"],
                    set_={"answer": answer, "created_at": func.clock_timestamp()},
                )
            )

    def sweep(self) -> None:
        """Deletes the readings no file holds once older than `unlinked_hours`.
        Never raises: a failure is logged without its text, and the next sweep
        tries again."""
        reading = SpreadsheetReadingRow
        held = or_(*(exists().where(row.sha256 == reading.sha256) for row in HOLDERS))
        try:
            with self.database.transaction() as db:
                swept = db.execute(
                    delete(reading).where(
                        reading.created_at
                        < func.now() - timedelta(hours=self.unlinked_hours),
                        ~held,
                    )
                ).rowcount
        except DatabaseNotConfigured:
            return
        except Exception as exc:
            logger.warning(
                "SPREADSHEET_READINGS_SWEEP_FAILED type=%s", type(exc).__name__
            )
            return
        if swept:
            logger.info("SPREADSHEET_READINGS_SWEPT count=%s", swept)

    async def _sweep_every(self, stop: asyncio.Event, seconds: float) -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), seconds)
            except TimeoutError:
                await asyncio.to_thread(self.sweep)
