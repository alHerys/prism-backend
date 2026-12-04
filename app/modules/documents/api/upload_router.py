"""Stored uploads: start one, send its parts, read where it stands
(data-contracts §23).

A part is the raw bytes of the file between two offsets, never base64, so a
part stays small enough to pass the proxy in front of the server. Each answer
names the parts the server holds; the one that makes them whole answers with
the file kept, or with the refusal its upload would get. Only the Akun that
started an upload reaches it; any other gets 404. Every route needs a session
(SessionGuard).
"""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.core.errors import ErrorResponse
from app.modules.accounts.api.guard import CurrentAccount

from ..application.uploads import SPREADSHEET, NewUpload, StoredUploads, UploadState
from ..contracts import DocumentError
from ..infrastructure.validation import spreadsheet_kind
from .spreadsheet_router import _filename
from .stored_router import read_bounded_body

router = APIRouter(
    tags=["dokumen"],
    responses={
        status: {"model": ErrorResponse} for status in (404, 413, 415, 422, 503)
    },
)

MIN_PART_BYTES = 1024
MAX_PART_BYTES = 8 * 1024 * 1024


class StartUploadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Metadata only: it says which kind of file this is and is not kept.
    filename: Annotated[str, Field(max_length=1024)]
    byte_size: Annotated[int, Field(strict=True, gt=0)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")]
    kind: Literal["SPREADSHEET", "PDF"]
    part_size: Annotated[int, Field(strict=True, ge=MIN_PART_BYTES, le=MAX_PART_BYTES)]


class StoredUploadOut(BaseModel):
    id: str
    kind: Literal["SPREADSHEET", "PDF"]
    byte_size: int
    sha256: str
    part_size: int
    part_count: int
    status: Literal["RECEIVING", "COMPLETE"]
    # The parts held, numbered from 1; every part once COMPLETE.
    parts: list[int]


def _uploads(request: Request) -> StoredUploads:
    return request.app.state.stored_uploads


def _json(state: UploadState) -> dict:
    return {
        "id": str(state.id),
        "kind": state.kind,
        "byte_size": state.byte_size,
        "sha256": state.sha256,
        "part_size": state.part_size,
        "part_count": state.part_count,
        "status": state.status,
        "parts": list(state.parts),
    }


def _extension(kind: str, filename: str) -> str:
    name = _filename(filename)
    if kind == SPREADSHEET:
        return spreadsheet_kind(name)[0]
    if name.rsplit(".", 1)[-1].lower() != "pdf":
        raise DocumentError("UNSUPPORTED_DOCUMENT", 415)
    return "pdf"


@router.post("/stored-files", response_model=StoredUploadOut)
async def start_upload(
    body: StartUploadIn, request: Request, account: CurrentAccount
) -> dict:
    """Starts sending a file, or goes on with it: the parts this Akun's
    upload of the same file already holds, or COMPLETE when it holds it all."""
    new = NewUpload(
        kind=body.kind,
        extension=_extension(body.kind, body.filename),
        byte_size=body.byte_size,
        sha256=body.sha256.lower(),
        part_size=body.part_size,
    )
    return _json(await run_in_threadpool(_uploads(request).start, account, new))


@router.get("/stored-files/{file_id}", response_model=StoredUploadOut)
async def read_upload(
    file_id: uuid.UUID, request: Request, account: CurrentAccount
) -> dict:
    return _json(await run_in_threadpool(_uploads(request).find, account, file_id))


@router.put(
    "/stored-files/{file_id}/parts/{number}",
    response_model=StoredUploadOut,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/octet-stream": {
                    "schema": {"type": "string", "format": "binary"}
                }
            },
        }
    },
)
async def put_part(
    file_id: uuid.UUID, number: int, request: Request, account: CurrentAccount
) -> dict:
    """Keeps one part. Sending a part again changes nothing; the part that
    makes the file whole answers once the file is checked and kept."""
    uploads = _uploads(request)
    state = await run_in_threadpool(uploads.find, account, file_id)
    if state.status != "RECEIVING":
        # The answer to an earlier send of the last part was lost.
        return _json(state)
    length = state.part_length(number)
    content = await read_bounded_body(request, length)
    if len(content) != length:
        raise DocumentError("INVALID_UPLOAD_PART")
    return _json(
        await run_in_threadpool(uploads.put_part, account, file_id, number, content)
    )
