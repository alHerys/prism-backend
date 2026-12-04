"""The spreadsheet reader's answers, kept in PostgreSQL (`spreadsheet_readings`).

A reading goes with the files that hold it (tables.py). A whole stored upload
holds it too, but one deleted leaves it to the setting from then on. One that
no file holds is swept once it is older than the setting: when the server
starts, then every hour while it runs (`sweeping`).
"""

import logging
from contextlib import AbstractAsyncContextManager
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, exists, func, or_
from sqlalchemy.dialects.postgresql import insert

from app.core import periodic
from app.core.database import Database, DatabaseNotConfigured
from app.modules.bank_data_oe.infrastructure.tables import HistoricalOERow
from app.modules.documents.infrastructure.tables import DocumentRow, StoredUploadRow
from app.modules.drive.infrastructure.tables import DriveFileRow

from ..spreadsheet.stored import ReadingKey
from .tables import SpreadsheetReadingRow

logger = logging.getLogger("app.extraction.spreadsheet")

SWEEP_SECONDS = 3600
# What holds a file a reading can be of; the triggers of migrations 0013 and
# 0016 name the same tables. A stored upload holds it once it is whole.
HOLDERS = (DocumentRow, HistoricalOERow, DriveFileRow)


class StoredReadings:
    def __init__(self, database: Database, *, unlinked_hours: float):
        self.database = database
        self.unlinked_hours = unlinked_hours

    def sweeping(self, every: float = SWEEP_SECONDS) -> AbstractAsyncContextManager:
        """Sweeps now, then after each `every` seconds while open."""
        return periodic.every(every, self.sweep)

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
        held = or_(
            *(exists().where(row.sha256 == reading.sha256) for row in HOLDERS),
            exists().where(
                StoredUploadRow.sha256 == reading.sha256,
                StoredUploadRow.status == "COMPLETE",
            ),
        )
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
