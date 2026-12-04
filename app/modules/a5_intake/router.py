"""Form A5 read before its Vendor is known (the drop area of a Pengadaan).

The PDF, named as a stored upload (data-contracts §23.5; a raw PDF body is
refused `415 STORED_FILE_REQUIRED`), goes through the same extraction seam as
an upload, but nothing is stored: the Evaluator reviews the candidate first,
and the PDF is uploaded to the Vendor when the Form A5 is published. One PDF
per request; batches are orchestrated by the frontend.
"""

import hashlib
from typing import Annotated

from fastapi import APIRouter, Header, Request

from app.core.errors import ErrorResponse
from app.modules.accounts.api.guard import CurrentAccount
from app.modules.documents.api.stored_router import PDF_BODY, read_checked_pdf
from app.modules.extraction.contracts import empty_candidate
from app.modules.extraction.service import FormA5Extraction

from .contracts import IntakeResult

router = APIRouter(
    prefix="/form-a5",
    tags=["Form A5 intake"],
    responses={
        status: {"model": ErrorResponse} for status in (404, 409, 413, 415, 422, 503)
    },
)


@router.post(
    "/extractions",
    response_model=IntakeResult,
    openapi_extra=PDF_BODY,
)
async def extract(
    request: Request,
    account: CurrentAccount,
    filename: Annotated[str, Header(alias="X-Document-Filename", max_length=2048)],
):
    _, pdf = await read_checked_pdf(request, filename, account)
    extraction: FormA5Extraction = request.app.state.form_a5_extraction
    result = await extraction.run(pdf)
    # A failed reading still answers: blank figures the Evaluator fills in.
    candidate = result.candidate or empty_candidate()
    return IntakeResult(
        sha256=hashlib.sha256(pdf).hexdigest(),
        candidate=candidate.model_dump(mode="json"),
        warnings=list(result.warnings),
    )
