"""Raw binary ingress: bounded before parsing, no multipart pre-spooling."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from starlette.concurrency import run_in_threadpool

from app.core.errors import ErrorResponse

from ..application.service import DocumentService
from ..contracts import DocumentError, DocumentMetadata, DocumentRole
from ..infrastructure.validation import PDF_MIME, XLSX_MIME, decode_filename


def _service(request: Request) -> DocumentService:
    return request.app.state.document_service


Service = Annotated[DocumentService, Depends(_service)]
router = APIRouter(
    prefix="/documents/procurements",
    tags=["documents"],
    responses={
        status: {"model": ErrorResponse} for status in (404, 409, 413, 415, 422, 503)
    },
)


@router.post(
    "/{p}",
    status_code=201,
    response_model=DocumentMetadata,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                PDF_MIME: {"schema": {"type": "string", "format": "binary"}},
                XLSX_MIME: {"schema": {"type": "string", "format": "binary"}},
            },
        }
    },
)
async def upload(
    p: UUID,
    request: Request,
    service: Service,
    role: DocumentRole,
    filename: Annotated[str, Header(alias="X-Document-Filename", max_length=2048)],
    vendor_id: Annotated[UUID | None, Query()] = None,
):
    name = decode_filename(filename)
    # FastAPI schema does not allocate a parsed body. Count actual stream bytes;
    # Content-Length is only an optional early rejection, never authoritative.
    length = request.headers.get("content-length")
    if length is not None:
        try:
            if int(length) < 0:
                raise ValueError
            if int(length) > service.max_upload_bytes:
                raise DocumentError("DOCUMENT_TOO_LARGE", 413)
        except ValueError as exc:
            raise DocumentError("INVALID_CONTENT_LENGTH") from exc
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > service.max_upload_bytes:
            raise DocumentError("DOCUMENT_TOO_LARGE", 413)
        content.extend(chunk)
    return await run_in_threadpool(
        service.upload,
        procurement_id=str(p),
        vendor_id=str(vendor_id) if vendor_id else None,
        role=role,
        filename=name,
        content_type=request.headers.get("content-type", ""),
        content=bytes(content),
    )


@router.get("/{p}", response_model=tuple[DocumentMetadata, ...])
def list_documents(p: UUID, service: Service):
    return service.list(str(p))


@router.get("/{p}/{d}", response_model=DocumentMetadata)
def get_document(p: UUID, d: UUID, service: Service):
    return service.get(str(p), str(d))
