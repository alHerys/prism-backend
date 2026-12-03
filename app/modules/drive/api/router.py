"""Folder Pengadaan over HTTP (data-contracts §19). Every route needs a session.

A check is started, then read until it is no longer RUNNING; Batal deletes it.
`source_url` of a checked file points to `/api/drive/files/{id}/content`, never
to Google.
"""

import uuid
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.core.database import SessionDep
from app.core.errors import ErrorResponse
from app.modules.accounts.api.guard import CurrentAccount

from ..application import service
from ..application.checks import DriveChecks
from ..domain.links import parse_link

router = APIRouter(
    tags=["drive"],
    responses={status: {"model": ErrorResponse} for status in (404, 409, 422, 503)},
)


class CheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    link: Annotated[str, Field(max_length=4000)]
    since_take_id: uuid.UUID | None = None


class ReadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_ids: Annotated[
        list[Annotated[str, Field(max_length=200)]], Field(max_length=1000)
    ]


class TakeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    check_id: uuid.UUID
    oe_file_id: Annotated[str | None, Field(max_length=200)] = None


def _checks(request: Request) -> DriveChecks:
    return request.app.state.drive_checks


CHECKS = "/procurements/{procurement_id}/drive/checks"


@router.post(CHECKS, status_code=202)
async def start_check(
    procurement_id: uuid.UUID,
    body: CheckIn,
    request: Request,
    account: CurrentAccount,
) -> dict[str, Any]:
    """Starts "Periksa folder": the folder is listed, and the check waits
    (LISTED) for the files to read. The answer is read from its address."""
    checks = _checks(request)
    target = parse_link(body.link)
    failed = target if isinstance(target, str) else None
    if failed is None and checks.client is None:
        # No service account key on this server: Drive is never called.
        failed = "CHECK_INTERRUPTED"
    check_id, baseline = await checks.transaction(
        lambda db: service.start_check(
            db, account, procurement_id, body.link, body.since_take_id, failed=failed
        )
    )
    if failed is None and not isinstance(target, str):
        checks.start(check_id, target, baseline)
    return await checks.transaction(service.read_check, procurement_id, check_id)


@router.post(CHECKS + "/{check_id}/read", status_code=202)
async def read_files(
    procurement_id: uuid.UUID, check_id: uuid.UUID, body: ReadIn, request: Request
) -> dict[str, Any]:
    """ "Baca N berkas": only these files of the listed folder are downloaded
    and read. On a finished check, Coba lagi reads these files again."""
    checks = _checks(request)
    chosen = await checks.transaction(
        service.choose, procurement_id, check_id, body.file_ids
    )
    checks.start_reading(check_id, chosen, procurement_id)
    return await checks.transaction(service.read_check, procurement_id, check_id)


@router.get(CHECKS + "/{check_id}")
def read_check(
    procurement_id: uuid.UUID, check_id: uuid.UUID, db: SessionDep
) -> dict[str, Any]:
    return service.read_check(db, procurement_id, check_id)


@router.delete(CHECKS + "/{check_id}", status_code=204)
async def cancel_check(
    procurement_id: uuid.UUID, check_id: uuid.UUID, request: Request
) -> Response:
    """Batal: the check stops and nothing of it is kept for the preview."""
    checks = _checks(request)
    await checks.transaction(service.cancel_check, procurement_id, check_id)
    checks.cancel(check_id)
    return Response(status_code=204)


@router.post("/drive/takes", status_code=201)
def take(body: TakeIn, db: SessionDep, account: CurrentAccount) -> dict[str, str]:
    """Ambil berkas (§19.2): the files the preview shows as taken, all or
    nothing, into one review batch."""
    return {"batch_id": str(service.take(db, account, body.check_id, body.oe_file_id))}


@router.post("/drive/batches/{batch_id}/items/{file_id}/skip", status_code=204)
def skip(
    batch_id: uuid.UUID,
    file_id: Annotated[str, Path(max_length=200)],
    db: SessionDep,
    account: CurrentAccount,
) -> Response:
    """Lewati dokumen."""
    service.skip(db, account, batch_id, file_id)
    return Response(status_code=204)


@router.delete("/procurements/{procurement_id}/drive/link", status_code=204)
def unlink(procurement_id: uuid.UUID, db: SessionDep) -> Response:
    """Ganti link."""
    service.unlink(db, procurement_id)
    return Response(status_code=204)


@router.get("/drive")
def overview(db: SessionDep) -> dict[str, Any]:
    """Linked folders and review batches of every Pengadaan."""
    return service.overview(db)


@router.get("/drive/files/{file_id}/content", response_class=Response)
async def file_content(file_id: uuid.UUID, request: Request) -> Response:
    checks = _checks(request)
    row, content = await checks.transaction(service.read_file, checks.files, file_id)
    name = row.name
    if not name.lower().endswith(f".{row.extension}"):
        name = f"{name}.{row.extension}"
    return Response(
        content=content,
        media_type=row.content_type,
        headers={
            "Content-Disposition": "inline; filename*=UTF-8''" + quote(name, safe=""),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
