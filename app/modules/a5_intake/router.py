"""Form A5 read before its Vendor is known (the drop area of a Pengadaan).

The PDF goes through the same extraction seam as an upload, but nothing is
stored: the Evaluator reviews the candidate first, and the PDF is uploaded to
the Vendor when the Form A5 is published. One PDF per request; batches are
orchestrated by the frontend.
"""

import hashlib
from typing import Annotated

from fastapi import APIRouter, Header, Request

from app.core.errors import ErrorResponse
from app.modules.documents.api.stored_router import read_checked_pdf
from app.modules.documents.infrastructure.validation import PDF_MIME
from app.modules.extraction.contracts import empty_candidate
from app.modules.extraction.service import FormA5Extraction

from .contracts import IntakeResult

router = APIRouter(
    prefix="/form-a5",
    tags=["Form A5 intake"],
    responses={status: {"model": ErrorResponse} for status in (413, 415, 422)},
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
    _, pdf = await read_checked_pdf(request, filename)
    extraction: FormA5Extraction = request.app.state.form_a5_extraction
    result = await extraction.run(pdf)
    # A failed reading still answers: blank figures the Evaluator fills in.
    candidate = result.candidate or empty_candidate()
    return IntakeResult(
        sha256=hashlib.sha256(pdf).hexdigest(),
        candidate=candidate.model_dump(mode="json"),
        warnings=list(result.warnings),
    )
