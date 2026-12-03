"""OE Historis from a Google Drive folder over HTTP (DEC-027). Every route
needs a session.

A check is started with the pasted link, then read until it is no longer
RUNNING; Batal deletes it. The link is answered, never kept. `source_url` of
a checked file is `/api/drive/files/{id}/content`, the bytes PRISM kept; the
browser opens their reading (`POST /api/spreadsheet-readings` with
`drive_file`, or its own OE reader where the server does not read) before
Ambil berkas.
"""

import json
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from app.core.database import SessionDep
from app.core.errors import ErrorResponse
from app.core.json_ingress import JSONLimitError, inspect_json
from app.modules.accounts.api.guard import CurrentAccount
from app.modules.documents.api.spreadsheet_router import (
    SHEET_BYTES,
    SHEET_DEPTH,
    SHEET_TOKENS,
)
from app.modules.documents.api.stored_router import read_bounded_body
from app.modules.documents.contracts import DocumentError
from app.modules.documents.spreadsheet_contracts import Sheet
from app.modules.drive.application.checks import DriveChecks
from app.modules.drive.domain.links import parse_link

from ..application import folder, service
from .router import HistoricalDocumentsOut, _document_json

router = APIRouter(
    prefix="/bank/drive",
    tags=["bank data oe"],
    responses={status: {"model": ErrorResponse} for status in (404, 409, 413, 422)},
)

# The readings of every OE of one folder in one body.
TAKE_BYTES = 2 * SHEET_BYTES
TAKE_TOKENS = 2 * SHEET_TOKENS
MAX_TAKE_FILES = 200


class CheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    link: Annotated[str, Field(max_length=4000)]


def _checks(request: Request) -> DriveChecks:
    return request.app.state.drive_checks


CHECKS = "/checks"


@router.post(CHECKS, status_code=202)
async def start_check(
    body: CheckIn, request: Request, account: CurrentAccount
) -> dict[str, Any]:
    """Starts "Periksa folder"; the answer is read from the check's address."""
    checks = _checks(request)
    target = parse_link(body.link)
    failed = target if isinstance(target, str) else None
    if failed is None and checks.client is None:
        # No service account key on this server: Drive is never called.
        failed = "CHECK_INTERRUPTED"
    check_id = await checks.transaction(
        lambda db: folder.start_check(db, account, failed=failed)
    )
    if failed is None and not isinstance(target, str):
        checks.start_work(check_id, folder.read_folder(checks, check_id, target))
    return await checks.transaction(folder.read_check, check_id)


@router.get(CHECKS + "/{check_id}")
def read_check(check_id: uuid.UUID, db: SessionDep) -> dict[str, Any]:
    return folder.read_check(db, check_id)


@router.delete(CHECKS + "/{check_id}", status_code=204)
async def cancel_check(check_id: uuid.UUID, request: Request) -> Response:
    """Batal: the check stops and nothing of it can be taken."""
    checks = _checks(request)
    await checks.transaction(folder.cancel_check, check_id)
    checks.cancel(check_id)
    return Response(status_code=204)


class ReadingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # The Drive file ID of the FolderFile.
    id: Annotated[str, Field(min_length=1, max_length=200)]
    # Of the bytes the browser read at `source_url`.
    sha256: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")]
    sheet: Sheet


class TakeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    check_id: uuid.UUID
    files: Annotated[list[ReadingIn], Field(min_length=1, max_length=MAX_TAKE_FILES)]


def _parse(body: bytes) -> tuple[TakeIn, list[dict[str, Any]]]:
    try:
        inspect_json(body, max_depth=SHEET_DEPTH + 2, max_tokens=TAKE_TOKENS)
    except JSONLimitError as exc:
        raise DocumentError(exc.code, exc.status) from exc
    try:
        take = TakeIn.model_validate_json(body)
    except ValidationError as exc:
        raise DocumentError("INVALID_SHEET") from exc
    return take, [file["sheet"] for file in json.loads(body)["files"]]


@router.post("/takes", status_code=201, response_model=HistoricalDocumentsOut)
async def take(request: Request, db: SessionDep, account: CurrentAccount) -> dict:
    """Ambil berkas, all or nothing: each OE the preview takes becomes one
    Draft OE Historis. `409 ALREADY_IN_BANK` when one of them entered Bank
    Data OE since the check; nothing is taken then."""
    body = await read_bounded_body(request, TAKE_BYTES)
    parsed, sheets = await run_in_threadpool(_parse, body)
    readings = [
        folder.Reading(file.id, file.sha256, sheet)
        for file, sheet in zip(parsed.files, sheets, strict=True)
    ]
    taken = await run_in_threadpool(
        folder.take,
        db,
        account,
        request.app.state.original_files,
        parsed.check_id,
        readings,
    )
    documents = {document.id: document for document in service.list_documents(db)}
    return {"items": [_document_json(documents[i]) for i in taken]}
