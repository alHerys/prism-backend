"""One bounded PDF per request; batches are orchestrated by the frontend."""

import hashlib
from typing import Annotated

from fastapi import APIRouter, Header, Request
from starlette.concurrency import run_in_threadpool

from app.core.errors import ErrorResponse
from app.modules.documents.contracts import DocumentError
from app.modules.documents.infrastructure.validation import (
    PDF_MIME,
    StructuralContentValidator,
    decode_filename,
)

from .contracts import IntakeResult

router = APIRouter(
    prefix="/form-a5",
    tags=["Form A5 intake"],
    responses={status: {"model": ErrorResponse} for status in (413, 415, 422, 503)},
)


@router.post(
    "/extractions",
    response_model=IntakeResult,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {PDF_MIME: {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def extract(
    request: Request,
    filename: Annotated[str, Header(alias="X-Document-Filename", max_length=2048)],
):
    limit = request.app.state.a5_upload_limit
    validator = StructuralContentValidator()
    name = decode_filename(filename)
    if validator.describe(name, request.headers.get("content-type", ""))[0] != "pdf":
        raise DocumentError("UNSUPPORTED_DOCUMENT", 415)
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > limit:
            raise DocumentError("DOCUMENT_TOO_LARGE", 413)
        content.extend(chunk)
    pdf = bytes(content)
    await run_in_threadpool(validator.validate, pdf, "pdf")
    candidate = await run_in_threadpool(request.app.state.a5_intelligence.extract, pdf)
    warnings = []
    if not candidate.vendor_name:
        warnings.append("Nama vendor belum dapat dipastikan; periksa Form A5.")
    for field in ("hpb", "hpj", "knb", "tkdn_barang", "tkdn_jasa"):
        evidence = getattr(candidate, field)
        if evidence.value is None:
            warnings.append(f"Nilai {field} perlu dilengkapi dari dokumen sumber.")
        elif evidence.quote is None or evidence.page is None:
            warnings.append(f"Bukti sumber {field} perlu diperiksa.")
    return IntakeResult(
        sha256=hashlib.sha256(pdf).hexdigest(), candidate=candidate, warnings=warnings
    )
