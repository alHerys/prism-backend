"""Documents of a Pengadaan: upload a Form A5, list documents, open the original.

Every route needs a session (SessionGuard). The upload body is the raw PDF;
its filename travels percent-encoded in `X-Document-Filename` and is metadata
only.
"""

import uuid
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.core.database import SessionDep
from app.core.errors import ErrorResponse
from app.modules.accounts.api.guard import CurrentAccount
from app.modules.extraction.service import FormA5Extraction

from ..application import stored
from ..application.ports import OriginalFiles
from ..contracts import DocumentError, DocumentRole
from ..infrastructure.validation import (
    PDF_MIME,
    StructuralContentValidator,
    decode_filename,
)

router = APIRouter(
    tags=["dokumen"],
    responses={
        status: {"model": ErrorResponse} for status in (404, 409, 413, 415, 422, 503)
    },
)


class ActorOut(BaseModel):
    account_id: str
    name: str


class ExtractionOut(BaseModel):
    provider: str
    status: Literal["EXTRACTED", "FAILED"]
    # data-contracts §5: vendor identity, five figures with evidence, and the
    # optional Komponen Biaya table. Null when the run failed.
    candidate: dict[str, Any] | None
    warnings: list[str]
    failure_code: str | None
    created_at: str


class DocumentOut(BaseModel):
    id: str
    procurement_id: str
    vendor_id: str | None
    role: Literal["FORM_A5", "OE", "VENDOR_BID"]
    original_filename: str
    content_type: str
    byte_size: int
    sha256: str
    uploaded_at: str
    uploaded_by: ActorOut
    superseded_by: str | None
    removed_at: str | None
    extraction: ExtractionOut | None


class DocumentList(BaseModel):
    items: list[DocumentOut]


def document_json(document: stored.StoredDocument) -> dict:
    extraction = document.extraction
    return {
        "id": str(document.id),
        "procurement_id": str(document.procurement_id),
        "vendor_id": str(document.vendor_id) if document.vendor_id else None,
        "role": document.role,
        "original_filename": document.original_filename,
        "content_type": document.content_type,
        "byte_size": document.byte_size,
        "sha256": document.sha256,
        "uploaded_at": document.uploaded_at.isoformat(),
        "uploaded_by": {
            "account_id": str(document.uploaded_by.account_id),
            "name": document.uploaded_by.name,
        },
        "superseded_by": str(document.superseded_by)
        if document.superseded_by
        else None,
        "removed_at": document.removed_at.isoformat() if document.removed_at else None,
        "extraction": None
        if extraction is None
        else {
            "provider": extraction.provider,
            "status": extraction.status,
            "candidate": extraction.candidate,
            "warnings": list(extraction.warnings),
            "failure_code": extraction.failure_code,
            "created_at": extraction.created_at.isoformat(),
        },
    }


async def read_bounded_body(request: Request, limit: int) -> bytes:
    """Counts the actual stream; Content-Length only allows an early refusal."""
    length = request.headers.get("content-length")
    if length is not None:
        try:
            if int(length) < 0:
                raise ValueError
        except ValueError as exc:
            raise DocumentError("INVALID_CONTENT_LENGTH") from exc
        if int(length) > limit:
            raise DocumentError("DOCUMENT_TOO_LARGE", 413)
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > limit:
            raise DocumentError("DOCUMENT_TOO_LARGE", 413)
        content.extend(chunk)
    return bytes(content)


async def read_checked_pdf(request: Request, filename: str) -> tuple[str, bytes]:
    """The filename and the PDF, refused when it is not a readable, unlocked PDF
    within the size limit. Nothing is extracted or stored yet."""
    name = decode_filename(filename)
    validator = StructuralContentValidator()
    extension, _ = validator.describe(name, request.headers.get("content-type", ""))
    if extension != "pdf":
        raise DocumentError("UNSUPPORTED_DOCUMENT", 415)
    content = await read_bounded_body(
        request, request.app.state.settings.max_upload_bytes
    )
    await run_in_threadpool(validator.validate, content, "pdf")
    return name, content


@router.post(
    "/procurements/{procurement_id}/documents",
    status_code=201,
    response_model=DocumentOut,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {PDF_MIME: {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def upload_document(
    procurement_id: uuid.UUID,
    request: Request,
    db: SessionDep,
    account: CurrentAccount,
    filename: Annotated[str, Header(alias="X-Document-Filename", max_length=2048)],
    role: Annotated[DocumentRole, Query()],
    vendor_id: Annotated[uuid.UUID | None, Query()] = None,
    replaces: Annotated[uuid.UUID | None, Query()] = None,
) -> dict:
    if role != DocumentRole.FORM_A5 or vendor_id is None:
        raise DocumentError("INVALID_DOCUMENT_ROLE")
    name, content = await read_checked_pdf(request, filename)
    # Runs before the database is touched, so no connection waits on a reader.
    extraction: FormA5Extraction = request.app.state.form_a5_extraction
    result = await extraction.run(content)
    files: OriginalFiles = request.app.state.original_files
    document = await run_in_threadpool(
        stored.upload,
        db,
        account,
        files,
        stored.NewUpload(
            procurement_id=procurement_id,
            vendor_id=vendor_id,
            role=role,
            filename=name,
            content_type=PDF_MIME,
            extension="pdf",
            content=content,
            replaces=replaces,
        ),
        result,
    )
    return document_json(document)


@router.get("/documents", response_model=DocumentList)
def list_all_documents(db: SessionDep) -> dict:
    """Every document of the team, for the pages to load at once."""
    return {"items": [document_json(d) for d in stored.list_documents(db)]}


@router.get("/procurements/{procurement_id}/documents", response_model=DocumentList)
def list_documents(procurement_id: uuid.UUID, db: SessionDep) -> dict:
    return {
        "items": [document_json(d) for d in stored.list_documents(db, procurement_id)]
    }


@router.get(
    "/procurements/{procurement_id}/documents/{document_id}/content",
    response_class=Response,
    responses={200: {"content": {PDF_MIME: {}}}},
)
def download_original(
    procurement_id: uuid.UUID,
    document_id: uuid.UUID,
    request: Request,
    db: SessionDep,
) -> Response:
    document, content = stored.read_original(
        db, request.app.state.original_files, procurement_id, document_id
    )
    return Response(
        content=content,
        media_type=document.content_type,
        headers={
            "Content-Disposition": "inline; filename*=UTF-8''"
            + quote(document.original_filename, safe=""),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
