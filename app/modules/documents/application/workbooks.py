"""The workbook a step names, and the table it names in that workbook's reading.

A step that takes a workbook (reading it, saving an OE, a Rincian Penawaran or
an OE Historis, finishing an OE Workspace) never takes its bytes in the body:
it names a Folder Pengadaan file PRISM keeps (`drive_file`) or a whole stored
upload of the Akun (`stored_file`, data-contracts §23.5). A body that still
sends the file as base64 `content` is refused `STORED_FILE_REQUIRED`. With a
stored upload a save may name its table by `sheet_id` in the reading of that
file (§22.7) instead of sending the table.
"""

import json
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app.modules.accounts.application.models import Account

from ..contracts import DocumentError, DocumentRole
from ..infrastructure.validation import SPREADSHEET_TYPES
from ..spreadsheet_contracts import Sheet
from .uploads import SPREADSHEET, StoredUploads

if TYPE_CHECKING:
    from app.modules.extraction.spreadsheet.reader import SpreadsheetReader


class NamedFile(Protocol):
    """A file PRISM keeps, named by its id and the SHA-256 of the bytes the
    browser holds."""

    @property
    def id(self) -> uuid.UUID: ...

    @property
    def sha256(self) -> str: ...


def exactly_one(*values: object) -> bool:
    """True when exactly one of `values` is given (not None)."""
    return sum(value is not None for value in values) == 1


def names_one_table(
    sheet: object | None, sheet_id: str | None, stored_file: NamedFile | None
) -> bool:
    """Exactly one of `sheet` and `sheet_id`; `sheet_id` names a table of the
    reading of a stored upload only."""
    return exactly_one(sheet, sheet_id) and (
        sheet_id is None or stored_file is not None
    )


def sent_content(error: ValidationError) -> bool:
    """True when the body was refused for sending the file itself as
    `content`, which no step takes any more (data-contracts §23.5)."""
    return any(
        e["type"] == "extra_forbidden" and tuple(e["loc"]) == ("content",)
        for e in error.errors()
    )


def refuse_sent_content(error: ValidationError) -> None:
    """`STORED_FILE_REQUIRED` for a body that sends the file as `content`."""
    if sent_content(error):
        raise DocumentError("STORED_FILE_REQUIRED") from error


async def workbook_file(
    uploads: StoredUploads,
    account: Account,
    *,
    stored_file: NamedFile | None = None,
    read_drive_file: Callable[[], tuple[str, bytes]] | None = None,
) -> tuple[str, bytes]:
    """The extension and bytes of the workbook a step names, exactly one way.

    A stored upload of `account` gives its own extension. A Folder Pengadaan
    file is read by `read_drive_file`, run in a thread, and refused
    `UNSUPPORTED_DOCUMENT` unless it is a spreadsheet."""
    if stored_file is not None:
        kept = await run_in_threadpool(
            uploads.take, account, stored_file.id, stored_file.sha256, SPREADSHEET
        )
        return kept.extension, kept.content
    if read_drive_file is None:
        raise DocumentError("STORED_FILE_REQUIRED")
    kept_extension, kept_content = await run_in_threadpool(read_drive_file)
    if kept_extension not in SPREADSHEET_TYPES:
        raise DocumentError("UNSUPPORTED_DOCUMENT", 415)
    return kept_extension, kept_content


async def read_table(
    reader: SpreadsheetReader,
    content: bytes,
    filename: str,
    role: DocumentRole,
    sheet_id: str,
) -> dict[str, Any]:
    """Table `sheet_id` of the reading of this file, as §22.1 answers it: the
    kept answer with the figures taken again from the file (§22.7), or a new
    reading when none is kept. `SHEET_NOT_IN_READING` when it has no such
    table."""
    reading = await reader.read(content, filename, role)
    for table in reading.sheets:
        if table.get("id") == sheet_id:
            # As the reading's JSON answer carries it, in the shape a sent
            # table must have.
            table = json.loads(json.dumps(table))
            try:
                Sheet.model_validate(table)
            except ValidationError as exc:
                raise DocumentError("INVALID_SHEET") from exc
            return table
    raise DocumentError("SHEET_NOT_IN_READING")
