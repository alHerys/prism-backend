"""Reading an OE or Rincian Penawaran XLSX on the server, without keeping it.

One JSON body: the file (base64, a Folder Pengadaan file PRISM keeps, or a
stored upload of this Akun, data-contracts §23.5), its name, and where the
Evaluator put it (`role`). The answer is the reading as a Draft: the document
kind, the detail table to use first, and every detail table in the `Sheet`
shape the upload and the review already take. The reading keeps no file of
its own; the upload stores it later. The AI's answer is kept, so the same file is
not read twice (data-contracts §22.7).
`/stream` reads the same body and answers as Server-Sent Events: `progress`
news of what the reader does and how long it may take, then one `result` (the
same body as the plain answer) or one `error` (`{status, code}`), so that the
Evaluator sees the reading move. A stream that goes away does not stop the
reading: its answer is kept, and the same file asked again joins or reuses it.
Only an Akun that is signed in reaches it (SessionGuard).
"""

import asyncio
from collections.abc import AsyncIterable, Callable
from functools import partial
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.errors import ErrorResponse
from app.modules.accounts.api.guard import CurrentAccount
from app.modules.accounts.application.models import Account
from app.modules.drive.application import service as drive
from app.modules.drive.contracts import exported_name
from app.modules.extraction.spreadsheet.reader import Progress, SpreadsheetReading

from ..application.workbooks import exactly_one, workbook_file
from ..contracts import DocumentError, DocumentRole
from .spreadsheet_router import DriveFileIn, _filename
from .stored_router import StoredFileIn, base64_limit, read_bounded_body

router = APIRouter(tags=["dokumen"])

# The stream is refused over HTTP only for a body over the limit; every other
# failure is an `error` event inside it, so the plain request alone declares them.
READING_ERRORS: dict[int | str, dict[str, Any]] = {
    status: {"model": ErrorResponse} for status in (404, 409, 413, 415, 422, 503)
}
STREAM_ERRORS: dict[int | str, dict[str, Any]] = {
    413: {
        "description": "Request body too large",
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/ErrorResponse"}
            }
        },
    }
}


class SpreadsheetReadingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: Annotated[str, Field(max_length=1024)]
    # The XLSX, base64; or `drive_file`, a file a folder check keeps, or
    # `stored_file`, a stored upload of this Akun, with the SHA-256 of the
    # bytes the browser holds. Exactly one of them.
    content: str | None = None
    drive_file: DriveFileIn | None = None
    stored_file: StoredFileIn | None = None
    # Where the Evaluator put the file; null when not known yet.
    role: Literal["OE", "VENDOR_BID"] | None = None


class SpreadsheetReadingOut(BaseModel):
    document_kind: Literal["OE", "VENDOR_BID", "NOT_INPUT"]
    sheet_id: str | None
    sheets: list[dict[str, Any]]


async def _body(request: Request) -> bytes:
    """The request body, within the upload limit. Read before a stream starts:
    once it has, the connection is only listened to for a disconnect."""
    limit = base64_limit(request.app.state.settings.max_spreadsheet_bytes) + 64 * 1024
    return await read_bounded_body(request, limit)


Body = Annotated[bytes, Depends(_body)]


@router.post(
    "/spreadsheet-readings",
    response_model=SpreadsheetReadingOut,
    responses=READING_ERRORS,
)
async def read_spreadsheet_file(
    request: Request, body: Body, account: CurrentAccount
) -> dict:
    """Reads the detail tables of an OE or Rincian Penawaran. The figures come
    from the cells; the result is a Draft. The same file is read once."""
    return _out(await _read(request, body, account))


@router.post(
    "/spreadsheet-readings/stream",
    response_class=EventSourceResponse,
    responses=STREAM_ERRORS,
)
async def stream_spreadsheet_reading(
    request: Request, body: Body, account: CurrentAccount
) -> AsyncIterable[ServerSentEvent]:
    """The same reading, with news of its steps on the way (module docstring).
    A body over the limit is refused as the plain request refuses it."""
    news: asyncio.Queue[Progress] = asyncio.Queue()
    reading = asyncio.ensure_future(_read(request, body, account, news.put_nowait))
    # A stream closed early leaves the reading to finish; its failure is
    # already logged by the reader.
    reading.add_done_callback(lambda task: task.cancelled() or task.exception())
    while not reading.done() or not news.empty():
        if news.empty():
            waiting = asyncio.ensure_future(news.get())
            await asyncio.wait({reading, waiting}, return_when=asyncio.FIRST_COMPLETED)
            if not waiting.done():
                waiting.cancel()
                continue
            step = waiting.result()
        else:
            step = news.get_nowait()
        yield ServerSentEvent(
            event="progress",
            data={
                "step": step.step,
                "done": step.done,
                "parts": step.parts,
                "seconds": step.seconds,
            },
        )
    failure = reading.exception()
    if isinstance(failure, DocumentError):
        yield ServerSentEvent(
            event="error", data={"status": failure.status, "code": failure.code}
        )
    elif failure is not None:
        raise failure
    else:
        yield ServerSentEvent(event="result", data=_out(reading.result()))


def _out(reading: SpreadsheetReading) -> dict:
    return {
        "document_kind": reading.document_kind,
        "sheet_id": reading.sheet_id,
        "sheets": list(reading.sheets),
    }


async def _read(
    request: Request,
    body: bytes,
    account: Account,
    progress: Callable[[Progress], None] | None = None,
) -> SpreadsheetReading:
    """The reading of the file the body names, telling `progress` its steps."""
    try:
        reading_in = SpreadsheetReadingIn.model_validate_json(body)
    except ValidationError as exc:
        raise DocumentError("INVALID_READING_REQUEST") from exc
    if not exactly_one(
        reading_in.content, reading_in.drive_file, reading_in.stored_file
    ):
        raise DocumentError("INVALID_READING_REQUEST")
    name = _filename(reading_in.filename)
    drive_file = reading_in.drive_file
    _, content = await workbook_file(
        request.app.state.stored_uploads,
        account,
        # The reader tells the kind from the name and the bytes.
        extension="",
        content=reading_in.content,
        stored_file=reading_in.stored_file,
        read_drive_file=None
        if drive_file is None
        else partial(_kept, request, drive_file),
    )
    if drive_file is not None:
        # A Google Sheet is kept as the XLSX it was exported to.
        name = exported_name(name)
    return await request.app.state.spreadsheet_reader.read(
        content,
        name,
        DocumentRole(reading_in.role) if reading_in.role else None,
        progress,
    )


def _kept(request: Request, drive_file: DriveFileIn) -> tuple[str, bytes]:
    """The bytes a folder check keeps, when they are the bytes the browser
    holds (same SHA-256): the review of a Folder Pengadaan sends no file.
    Read in a short transaction of its own, so none stays open while the
    reader waits on the AI."""
    with request.app.state.database.transaction() as db:
        return drive.stored_for_reading(
            db, request.app.state.original_files, drive_file.id, drive_file.sha256
        )
