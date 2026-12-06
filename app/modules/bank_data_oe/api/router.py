"""Bank Data OE over HTTP: OE Historis, Referensi Historis and Bantuan Estimasi.

The upload is one JSON body naming the workbook, a stored upload of this Akun
(`stored_file`, data-contracts §23.5), with the table read from it, as for an
OE Pengadaan: the table the server's spreadsheet reader answered (§22), or the
browser's own reading where the server does not read; or only the `sheet_id`
of the reading in place of the table. A body that still sends the workbook as
base64 `content` is refused `STORED_FILE_REQUIRED`; the body is bounded before
it is parsed. Money travels as decimal text.
"""

import json
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from app.core.database import SessionDep
from app.core.errors import ErrorResponse
from app.core.json_ingress import JSONLimitError, inspect_json
from app.modules.accounts.api.guard import CurrentAccount
from app.modules.documents.api.spreadsheet_router import (
    SHEET_DEPTH,
    SHEET_TOKENS,
    UPLOAD_BODY_BYTES,
    _filename,
)
from app.modules.documents.api.stored_router import StoredFileIn, read_bounded_body
from app.modules.documents.application.workbooks import (
    names_one_table,
    read_table,
    refuse_sent_content,
    workbook_file,
)
from app.modules.documents.contracts import DocumentError, DocumentRole
from app.modules.documents.infrastructure.validation import (
    SPREADSHEET_TYPES,
    XLSX_MIME,
    StructuralContentValidator,
    kept_extension,
    spreadsheet_kind,
)
from app.modules.documents.spreadsheet_contracts import Sheet

from ..application import service, workspace
from ..application.service import BankError
from ..domain.estimate import plain, unit_total

router = APIRouter(
    prefix="/bank",
    tags=["bank data oe"],
    responses={
        status: {"model": ErrorResponse} for status in (404, 409, 413, 415, 422, 503)
    },
)

Revision = Annotated[int, Field(strict=True, ge=1)]


def _decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else plain(value)


class ActorOut(BaseModel):
    account_id: uuid.UUID
    name: str


class HistoricalDocumentOut(BaseModel):
    id: uuid.UUID
    filename: str
    byte_size: int
    sha256: str
    sheet_name: str
    warnings: list[str]
    # Item Pekerjaan with a Satuan, and the references published from them.
    item_count: int
    reference_count: int
    function_name: str | None
    period: str | None
    # DRAFT (Draft), CONFIRMED (Terkonfirmasi), PUBLISHED (Dipublikasikan).
    status: str
    revision: int
    acknowledged: bool
    uploaded_at: datetime
    uploaded_by: ActorOut
    updated_at: datetime
    updated_by: ActorOut
    confirmed_at: datetime | None
    confirmed_by: ActorOut | None
    published_at: datetime | None
    published_by: ActorOut | None


class CheckOut(BaseModel):
    code: str
    reason: str


class HistoricalItemOut(BaseModel):
    description: str
    unit: str
    material: str | None
    services: str | None
    location: str
    # The spreadsheet reader's "Perlu dicek" labels on the row; none from the
    # browser's reader.
    checks: list[CheckOut]


class HistoricalDocumentDetailOut(HistoricalDocumentOut):
    items: list[HistoricalItemOut]


class HistoricalDocumentsOut(BaseModel):
    items: list[HistoricalDocumentOut]


def _actor(actor: service.Actor | None) -> dict | None:
    return (
        None if actor is None else {"account_id": actor.account_id, "name": actor.name}
    )


def _document_json(document: service.HistoricalDocument) -> dict:
    return {
        "id": document.id,
        "filename": document.filename,
        "byte_size": document.byte_size,
        "sha256": document.sha256,
        "sheet_name": document.sheet_name,
        "warnings": list(document.warnings),
        "item_count": document.item_count,
        "reference_count": document.reference_count,
        "function_name": document.function_name,
        "period": document.period,
        "status": document.status,
        "revision": document.revision,
        "acknowledged": document.acknowledged,
        "uploaded_at": document.uploaded_at,
        "uploaded_by": _actor(document.uploaded_by),
        "updated_at": document.updated_at,
        "updated_by": _actor(document.updated_by),
        "confirmed_at": document.confirmed_at,
        "confirmed_by": _actor(document.confirmed_by),
        "published_at": document.published_at,
        "published_by": _actor(document.published_by),
    }


def _detail(db, document_id: uuid.UUID) -> dict:
    document, items = service.get_document(db, document_id)
    return {
        **_document_json(document),
        "items": [
            {
                "description": item.description,
                "unit": item.unit,
                "material": _decimal_text(item.material),
                "services": _decimal_text(item.services),
                "location": item.location,
                "checks": [
                    {"code": code, "reason": reason} for code, reason in item.checks
                ],
            }
            for item in items
        ],
    }


class HistoricalUploadIn(BaseModel):
    """`sheet` is the `SpreadsheetSheet` of the OE table as read, with its
    `heading` (kop) when read, or `sheet_id` names it in the reading of the
    `stored_file`; exactly one of them. `stored_file` names the original
    .xlsx, .xlsm or .xls."""

    model_config = ConfigDict(extra="forbid")
    filename: Annotated[str, Field(max_length=1024)]
    stored_file: StoredFileIn
    sheet: Sheet | None = None
    sheet_id: Annotated[str, Field(min_length=1, max_length=400)] | None = None


def _parse(body: bytes) -> tuple[HistoricalUploadIn, dict[str, Any] | None]:
    try:
        inspect_json(body, max_depth=SHEET_DEPTH, max_tokens=SHEET_TOKENS)
    except JSONLimitError as exc:
        raise DocumentError(exc.code, exc.status) from exc
    try:
        upload = HistoricalUploadIn.model_validate_json(body)
    except ValidationError as exc:
        refuse_sent_content(exc)
        raise DocumentError("INVALID_SHEET") from exc
    return upload, json.loads(body).get("sheet")


@router.post(
    "/historical-documents",
    status_code=201,
    response_model=HistoricalDocumentDetailOut,
)
async def upload_historical(
    request: Request, db: SessionDep, account: CurrentAccount
) -> dict:
    """Uploads an OE Historis with the table read from it, as a
    Draft. Contents already in Bank Data OE are refused `ALREADY_IN_BANK`."""
    settings = request.app.state.settings
    body = await read_bounded_body(request, UPLOAD_BODY_BYTES)
    upload, sheet = await run_in_threadpool(_parse, body)
    name = _filename(upload.filename)
    # A name that is no workbook is refused before anything is read.
    spreadsheet_kind(name)
    if not names_one_table(upload.sheet, upload.sheet_id, upload.stored_file):
        raise DocumentError("INVALID_SHEET")
    extension, content = await workbook_file(
        request.app.state.stored_uploads, account, stored_file=upload.stored_file
    )
    if upload.sheet_id is not None:
        sheet = await read_table(
            request.app.state.spreadsheet_reader,
            content,
            name,
            DocumentRole.OE,
            upload.sheet_id,
        )
    if len(content) > settings.max_spreadsheet_bytes:
        raise DocumentError("DOCUMENT_TOO_LARGE", 413)
    await run_in_threadpool(StructuralContentValidator().validate, content, extension)
    # Kept as what it is (.xlsx, .xlsm or .xls), whatever its name says.
    content_type = SPREADSHEET_TYPES[kept_extension(content, extension)]
    document_id = await run_in_threadpool(
        service.upload,
        db,
        account,
        request.app.state.original_files,
        service.NewHistorical(
            filename=name, content_type=content_type, content=content, sheet=sheet
        ),
    )
    return _detail(db, document_id)


@router.get("/historical-documents", response_model=HistoricalDocumentsOut)
def list_historical(db: SessionDep) -> dict:
    """Every OE Historis, newest upload first."""
    return {"items": [_document_json(d) for d in service.list_documents(db)]}


DOCUMENT = "/historical-documents/{document_id}"


@router.get(DOCUMENT, response_model=HistoricalDocumentDetailOut)
def read_historical(document_id: uuid.UUID, db: SessionDep) -> dict:
    return _detail(db, document_id)


@router.get(
    DOCUMENT + "/content",
    response_class=Response,
    responses={200: {"content": {XLSX_MIME: {}}}},
)
def download_historical(
    document_id: uuid.UUID, request: Request, db: SessionDep
) -> Response:
    row, content = service.read_original(
        db, request.app.state.original_files, document_id
    )
    return Response(
        content=content,
        media_type=row.content_type,
        headers={
            "Content-Disposition": "inline; filename*=UTF-8''"
            + quote(row.original_filename, safe=""),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


class MetadataIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: Revision
    function_name: Annotated[str, Field(max_length=200)]
    period: Annotated[str, Field(max_length=16)]


@router.put(DOCUMENT + "/metadata", response_model=HistoricalDocumentDetailOut)
def set_metadata(
    document_id: uuid.UUID, body: MetadataIn, db: SessionDep, account: CurrentAccount
) -> dict:
    """Sets the Fungsi (one of 15) and periode (four-digit year). A change makes
    the OE Historis a Draft again."""
    service.set_metadata(
        db,
        account,
        document_id,
        body.expected_revision,
        body.function_name,
        body.period,
    )
    return _detail(db, document_id)


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: Revision
    acknowledged: bool


@router.post(DOCUMENT + "/confirmation", response_model=HistoricalDocumentDetailOut)
def confirm(
    document_id: uuid.UUID, body: ConfirmIn, db: SessionDep, account: CurrentAccount
) -> dict:
    service.confirm(db, account, document_id, body.expected_revision, body.acknowledged)
    return _detail(db, document_id)


class PublishIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: Revision


@router.post(DOCUMENT + "/publication", response_model=HistoricalDocumentDetailOut)
def publish(
    document_id: uuid.UUID, body: PublishIn, db: SessionDep, account: CurrentAccount
) -> dict:
    """Publishes a confirmed OE Historis whose Fungsi and periode are set."""
    service.publish(db, account, document_id, body.expected_revision)
    return _detail(db, document_id)


class SummaryOut(BaseModel):
    reference_count: int
    # Every Satuan Standar of the Referensi Historis, for the Satuan choices.
    units: list[str]
    # OE Historis by status.
    documents: dict[str, int]


@router.get("/summary", response_model=SummaryOut)
def read_summary(db: SessionDep) -> dict:
    found = service.summary(db)
    return {
        "reference_count": found.reference_count,
        "units": list(found.units),
        "documents": {
            "draft": found.draft,
            "confirmed": found.confirmed,
            "published": found.published,
        },
    }


class ReferenceOut(BaseModel):
    id: str
    # HISTORICAL_OE or PROCUREMENT_OE.
    source: str
    document_id: uuid.UUID
    document_name: str
    procurement_id: uuid.UUID | None
    function_name: str
    period: str
    description: str
    unit: str
    # Decimal text in `unit`, or null.
    volume: str | None
    # Kelompok induk: the uraian of the row directly above the Item, or null.
    group: str | None
    material: str | None
    services: str | None
    # Harga Satuan per Satuan: Material + Jasa, an empty price counted as 0.
    total: str
    location: str
    # An Acuan Mirip (DEC-031): found by meaning, not by every word.
    similar: bool


def _reference_json(ref: service.HistoricalReference, *, similar: bool) -> dict:
    return {
        "id": ref.id,
        "source": ref.source,
        "document_id": ref.document_id,
        "document_name": ref.document_name,
        "procurement_id": ref.procurement_id,
        "function_name": ref.function_name,
        "period": ref.period,
        "description": ref.description,
        "unit": ref.unit,
        "volume": _decimal_text(ref.volume),
        "group": ref.group,
        "material": _decimal_text(ref.material),
        "services": _decimal_text(ref.services),
        "total": plain(unit_total(ref.material, ref.services)),
        "location": ref.location,
        "similar": similar,
    }


class EstimateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: Annotated[str, Field(max_length=5000)]
    unit: Annotated[str, Field(max_length=1000)]
    # Decimal text, such as 10 or 2.5.
    quantity: Annotated[str, Field(max_length=80)]
    # "Pakai acuan mirip": price the Acuan Mirip with the references found by
    # words. They are found again by the same rule; nothing is kept between.
    use_similar: bool = False


class EstimateOut(BaseModel):
    """Figures are decimal text from `references` alone, or null when there
    are none."""

    # The Satuan Standar searched; each reference keeps its own Satuan.
    unit: str
    # By words, then the Acuan Mirip with `use_similar` (`similar` true).
    references: list[ReferenceOut]
    # Acuan Mirip found but not priced; empty with `use_similar`.
    similar_candidates: list[ReferenceOut]
    # The search by meaning failed: the figures stand on words alone.
    similar_unavailable: bool
    material_unit_price: str | None
    services_unit_price: str | None
    unit_price: str | None
    material_total: str | None
    services_total: str | None
    total: str | None


@router.post("/estimate", response_model=EstimateOut)
async def estimate(body: EstimateIn, request: Request) -> dict:
    """Bantuan Estimasi for one Item Pekerjaan. Nothing is saved."""
    result = await service.estimate(
        request.app.state.database,
        request.app.state.similar_search,
        body.description,
        body.unit,
        body.quantity,
        use_similar=body.use_similar,
    )
    e = result.estimate
    return {
        "unit": e.unit,
        "references": [
            _reference_json(r, similar=r.id in result.similar_ids)
            for r in result.references
        ],
        "similar_candidates": [
            _reference_json(r, similar=True) for r in result.similar_candidates
        ],
        "similar_unavailable": result.similar_unavailable,
        "material_unit_price": _decimal_text(e.material_unit_price),
        "services_unit_price": _decimal_text(e.services_unit_price),
        "unit_price": _decimal_text(e.unit_price),
        "material_total": _decimal_text(e.material_total),
        "services_total": _decimal_text(e.services_total),
        "total": _decimal_text(e.total),
    }


# --- OE Workspace ----------------------------------------------------------

WORKSPACE = "/workspaces/{procurement_id}"
# A tree: rows inside Kelompok, each a dict with its typed harga.
TREE_BYTES = 8 * 1024 * 1024
TREE_TOKENS = 1_000_000
TREE_DEPTH = 40


class TypedPriceOut(BaseModel):
    material: str
    service: str


class WorkspaceDraftOut(BaseModel):
    # DRAFT (Draft) or DONE (Selesai, read only).
    status: str
    revision: int
    # The page's OeNode[] as kept: {id, kind: group|item, description,
    # quantity?, unit?, typed?: {material, service}, similar_accepted?,
    # children}; every Item carries similar_accepted.
    tree: list[dict[str, Any]]
    created_at: datetime
    created_by: ActorOut
    updated_at: datetime
    updated_by: ActorOut
    # Selesai: the OE Pengadaan it became and the harga satuan of each Item by
    # id, as it was finished.
    document_id: uuid.UUID | None
    prices: dict[str, TypedPriceOut] | None
    finished_at: datetime | None
    finished_by: ActorOut | None


class WorkspaceOut(BaseModel):
    procurement_id: uuid.UUID
    # none (Belum ada), draft (Draft), done (Selesai), uploaded (Diunggah).
    oe_status: str
    # Only while oe_status is draft or done.
    draft: WorkspaceDraftOut | None


def _workspace_json(found: workspace.Workspace) -> dict:
    draft = found.draft
    return {
        "procurement_id": found.procurement_id,
        "oe_status": found.oe_status,
        "draft": None
        if draft is None
        else {
            "status": draft.status,
            "revision": draft.revision,
            "tree": draft.tree,
            "created_at": draft.created_at,
            "created_by": _actor(draft.created_by),
            "updated_at": draft.updated_at,
            "updated_by": _actor(draft.updated_by),
            "document_id": draft.document_id,
            "prices": draft.prices,
            "finished_at": draft.finished_at,
            "finished_by": _actor(draft.finished_by),
        },
    }


class SaveWorkspaceIn(BaseModel):
    """`expected_revision` is null while the Pengadaan has no Draft."""

    model_config = ConfigDict(extra="forbid")
    expected_revision: Revision | None
    tree: list[Any]


class FinishWorkspaceIn(SaveWorkspaceIn):
    """The tree as finished, the harga satuan of each Item by id as the table
    shows them, and the XLSX the page wrote from them (a `stored_file`) with
    the table the browser read from it: PRISM's own layout, which the
    server's reader does not read."""

    prices: dict[str, Any]
    filename: Annotated[str, Field(max_length=1024)]
    stored_file: StoredFileIn
    sheet: Sheet


def _parse_json(body: bytes, model, *, depth: int, tokens: int):
    try:
        inspect_json(body, max_depth=depth, max_tokens=tokens)
    except JSONLimitError as exc:
        raise DocumentError(exc.code, exc.status) from exc
    try:
        return model.model_validate_json(body), json.loads(body)
    except ValidationError as exc:
        refuse_sent_content(exc)
        sheet = any(
            error["loc"][:1] in (("sheet",), ("stored_file",)) for error in exc.errors()
        )
        raise BankError("INVALID_SHEET" if sheet else "INVALID_TREE") from exc


@router.get(WORKSPACE, response_model=WorkspaceOut)
def read_workspace(procurement_id: uuid.UUID, db: SessionDep) -> dict:
    """The OE status of the Pengadaan and its Draft, Draft or Selesai."""
    return _workspace_json(workspace.get(db, procurement_id))


@router.put(WORKSPACE, response_model=WorkspaceOut)
async def save_workspace(
    procurement_id: uuid.UUID, request: Request, db: SessionDep, account: CurrentAccount
) -> dict:
    """Keeps the tree. The first work saved starts the Draft; an empty tree
    without a Draft keeps nothing."""
    body = await read_bounded_body(request, TREE_BYTES)
    parsed, raw = await run_in_threadpool(
        _parse_json, body, SaveWorkspaceIn, depth=TREE_DEPTH, tokens=TREE_TOKENS
    )
    found = await run_in_threadpool(
        workspace.save,
        db,
        account,
        procurement_id,
        parsed.expected_revision,
        raw["tree"],
    )
    return _workspace_json(found)


@router.delete(WORKSPACE, response_model=WorkspaceOut)
def discard_workspace(
    procurement_id: uuid.UUID,
    expected_revision: Annotated[int, Query(ge=1)],
    db: SessionDep,
    account: CurrentAccount,
) -> dict:
    """ "Hapus draft": the Pengadaan is Belum ada again."""
    return _workspace_json(
        workspace.discard(db, account, procurement_id, expected_revision)
    )


@router.post(WORKSPACE + "/completion", response_model=WorkspaceOut)
async def finish_workspace(
    procurement_id: uuid.UUID, request: Request, db: SessionDep, account: CurrentAccount
) -> dict:
    """Selesaikan OE: the written XLSX becomes the confirmed OE Pengadaan and
    the Draft Selesai, in one transaction."""
    settings = request.app.state.settings
    body = await read_bounded_body(request, UPLOAD_BODY_BYTES + TREE_BYTES)
    parsed, raw = await run_in_threadpool(
        _parse_json,
        body,
        FinishWorkspaceIn,
        depth=TREE_DEPTH,
        tokens=SHEET_TOKENS + TREE_TOKENS,
    )
    name = _filename(parsed.filename)
    validator = StructuralContentValidator()
    extension, content_type = validator.describe(name, XLSX_MIME)
    if extension != "xlsx":
        raise DocumentError("UNSUPPORTED_DOCUMENT", 415)
    kept, content = await workbook_file(
        request.app.state.stored_uploads, account, stored_file=parsed.stored_file
    )
    if kept != "xlsx":
        raise DocumentError("UNSUPPORTED_DOCUMENT", 415)
    if len(content) > settings.max_upload_bytes:
        raise DocumentError("DOCUMENT_TOO_LARGE", 413)
    await run_in_threadpool(validator.validate, content, "xlsx")
    found = await run_in_threadpool(
        workspace.finish,
        db,
        account,
        request.app.state.original_files,
        procurement_id,
        parsed.expected_revision,
        raw["tree"],
        raw["prices"],
        workspace.FinishedFile(
            filename=name,
            content_type=content_type,
            content=content,
            sheet=raw["sheet"],
        ),
    )
    return _workspace_json(found)


def install_error_handler(application) -> None:
    from fastapi.responses import JSONResponse

    @application.exception_handler(BankError)
    async def bank_error(request, exc):
        return JSONResponse(
            status_code=exc.status,
            content={
                "error": {
                    "code": exc.code,
                    "message": "The Bank Data OE command was rejected.",
                    "issues": [],
                }
            },
        )
