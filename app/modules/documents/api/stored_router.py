"""Documents of a Pengadaan: upload a Form A5, list documents, open the original.

Every route needs a session (SessionGuard). The upload body is the raw PDF;
its filename travels percent-encoded in `X-Document-Filename` and is metadata
only.
"""

import uuid
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.core.database import SessionDep
from app.core.errors import ErrorResponse
from app.modules.accounts.api.guard import CurrentAccount
from app.modules.extraction.service import FormA5Extraction

from ..application import review as review_service
from ..application import stored
from ..application.ports import OriginalFiles
from ..contracts import DocumentError, DocumentRole
from ..domain.form_a5_review import A5_FIGURES, text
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


class WarningOut(BaseModel):
    id: str
    message: str


class CostLineOut(BaseModel):
    name: str
    domestic: str
    foreign: str
    total: str


class CostTotalOut(BaseModel):
    domestic: str
    foreign: str
    total: str


class PrintedCostsOut(BaseModel):
    goods: CostTotalOut
    services: CostTotalOut
    combined: CostTotalOut
    offer_total: str


class CostComponentsOut(BaseModel):
    goods: list[CostLineOut]
    services: list[CostLineOut]
    printed: PrintedCostsOut


class FiguresOut(BaseModel):
    hpb: str | None
    hpj: str | None
    knb: str | None
    tkdn_barang: str | None
    tkdn_jasa: str | None


class ReviewOut(BaseModel):
    """The Evaluator's figures. TKDN is a ratio 0–1; amounts are decimal text.
    `komponen_biaya` holds the source figures and printed totals; with it, HPB
    and HPJ are its computed sub jumlah."""

    revision: int
    status: Literal["REVIEW_REQUIRED", "CONFIRMED"]
    values: FiguresOut
    komponen_biaya: CostComponentsOut | None
    warnings: list[WarningOut]
    verified_issue_ids: list[str]
    corrected_fields: list[str]
    updated_at: str | None
    updated_by: ActorOut | None
    confirmed_at: str | None
    confirmed_by: ActorOut | None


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
    # Form A5 only.
    review: ReviewOut | None


class DocumentList(BaseModel):
    items: list[DocumentOut]


def _actor(actor) -> dict | None:
    if actor is None:
        return None
    return {"account_id": str(actor.account_id), "name": actor.name}


def _amounts(total) -> dict:
    return {
        "domestic": text(total.domestic),
        "foreign": text(total.foreign),
        "total": text(total.total),
    }


def review_json(review: review_service.Review) -> dict:
    values = review.values
    table = values.table
    return {
        "revision": review.revision,
        "status": review.status,
        "values": {
            f: None if (v := getattr(values, f)) is None else text(v)
            for f in A5_FIGURES
        },
        "komponen_biaya": None
        if table is None
        else {
            "goods": [{"name": x.name, **_amounts(x)} for x in table.goods],
            "services": [{"name": x.name, **_amounts(x)} for x in table.services],
            "printed": {
                "goods": _amounts(table.printed_goods),
                "services": _amounts(table.printed_services),
                "combined": _amounts(table.printed_combined),
                "offer_total": text(table.printed_offer_total),
            },
        },
        "warnings": [{"id": w.id, "message": w.message} for w in review.warnings],
        "verified_issue_ids": list(review.verified_issue_ids),
        "corrected_fields": list(review.corrected_fields),
        "updated_at": review.updated_at.isoformat() if review.updated_at else None,
        "updated_by": _actor(review.updated_by),
        "confirmed_at": review.confirmed_at.isoformat()
        if review.confirmed_at
        else None,
        "confirmed_by": _actor(review.confirmed_by),
    }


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
        "review": review_json(document.review) if document.review else None,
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


# --- review, confirmation and removal ----------------------------------------

Revision = Annotated[int, Field(strict=True, ge=1)]


class CostLineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(max_length=200)]
    domestic: Annotated[str, Field(max_length=80)]
    foreign: Annotated[str, Field(max_length=80)]
    total: Annotated[str, Field(max_length=80)]


class CostTotalIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domestic: Annotated[str, Field(max_length=80)]
    foreign: Annotated[str, Field(max_length=80)]
    total: Annotated[str, Field(max_length=80)]


class PrintedCostsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    goods: CostTotalIn
    services: CostTotalIn
    combined: CostTotalIn
    offer_total: Annotated[str, Field(max_length=80)]


class CostComponentsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    goods: Annotated[list[CostLineIn], Field(max_length=200)]
    services: Annotated[list[CostLineIn], Field(max_length=200)]
    printed: PrintedCostsIn


class FiguresIn(BaseModel):
    """Decimal text; TKDN as a ratio 0–1. Checked by the review rules."""

    model_config = ConfigDict(extra="forbid")
    hpb: Annotated[str, Field(max_length=80)]
    hpj: Annotated[str, Field(max_length=80)]
    knb: Annotated[str, Field(max_length=80)]
    tkdn_barang: Annotated[str, Field(max_length=80)]
    tkdn_jasa: Annotated[str, Field(max_length=80)]


class SaveReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: Revision
    values: FiguresIn
    # Only for a Form A5 whose candidate printed the table.
    komponen_biaya: CostComponentsIn | None = None


class ConfirmReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: Revision
    verified_issue_ids: Annotated[list[str], Field(max_length=1000)]


DOCUMENT = "/procurements/{procurement_id}/documents/{document_id}"


@router.get(DOCUMENT, response_model=DocumentOut)
def read_document(
    procurement_id: uuid.UUID, document_id: uuid.UUID, db: SessionDep
) -> dict:
    return document_json(stored.get_document(db, procurement_id, document_id))


@router.get(DOCUMENT + "/review", response_model=ReviewOut)
def read_review(
    procurement_id: uuid.UUID, document_id: uuid.UUID, db: SessionDep
) -> dict:
    return review_json(review_service.get_review(db, procurement_id, document_id))


@router.put(DOCUMENT + "/review", response_model=DocumentOut)
def save_review(
    procurement_id: uuid.UUID,
    document_id: uuid.UUID,
    body: SaveReviewIn,
    db: SessionDep,
    account: CurrentAccount,
) -> dict:
    """Saves corrected figures. A change raises the revision and undoes a
    confirmation; the same figures change nothing."""
    review_service.save_review(
        db,
        account,
        procurement_id,
        document_id,
        review_service.Correction(
            expected_revision=body.expected_revision,
            values=body.values.model_dump(),
            komponen_biaya=body.komponen_biaya.model_dump()
            if body.komponen_biaya is not None
            else None,
        ),
    )
    return document_json(stored.get_document(db, procurement_id, document_id))


@router.post(DOCUMENT + "/review/confirmation", response_model=DocumentOut)
def confirm_review(
    procurement_id: uuid.UUID,
    document_id: uuid.UUID,
    body: ConfirmReviewIn,
    db: SessionDep,
    account: CurrentAccount,
) -> dict:
    """Confirms the figures of this revision; every warning must be verified."""
    review_service.confirm_review(
        db,
        account,
        procurement_id,
        document_id,
        body.expected_revision,
        body.verified_issue_ids,
    )
    return document_json(stored.get_document(db, procurement_id, document_id))


@router.delete(DOCUMENT, response_model=DocumentOut)
def remove_document(
    procurement_id: uuid.UUID,
    document_id: uuid.UUID,
    expected_revision: Annotated[int, Query(ge=1)],
    db: SessionDep,
    account: CurrentAccount,
) -> dict:
    """Marks the document removed; the file and its review stay readable."""
    review_service.remove_document(
        db, account, procurement_id, document_id, expected_revision
    )
    return document_json(stored.get_document(db, procurement_id, document_id))
