"""Spreadsheet readings kept so that the AI never reads the same file twice.

A reading is document data: it goes with the last document, OE Historis or
downloaded Drive file that holds the same file, by the triggers of migration
0013, whatever deletes them (a TRUNCATE included). A whole stored upload holds
it too; the last one deleted sets its `created_at` to then (migration 0017),
so it is kept for the hours below once more, should the file be sent again. A
reading no such file holds is deleted after
`PRISM_SPREADSHEET_UNLINKED_READING_HOURS` (`readings.StoredReadings.sweep`).
"""

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, Integer, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class SpreadsheetReadingRow(Base):
    """The AI's answer for one workbook: structure and cell addresses, never a
    figure (data-contracts §22.3). The tables are read again from the file with
    it, so where the Evaluator put the file still sets the sheet warnings."""

    __tablename__ = "spreadsheet_readings"
    __table_args__ = (
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="sha256"),
        CheckConstraint("reader_version >= 1", name="reader_version"),
    )

    # The file's contents, the model asked and the version of what was asked.
    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    model: Mapped[str] = mapped_column(String(200), primary_key=True)
    reader_version: Mapped[int] = mapped_column(Integer, primary_key=True)
    answer: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # When kept, or when the last stored upload holding it was deleted.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
