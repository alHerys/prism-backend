"""OE and Rincian Penawaran: upload with the reading, read the table, save
and confirm. Removal and the original file share the document routes
(`stored_router`).

The upload is one JSON body holding the workbook (.xlsx, .xlsm or .xls,
base64, kept as it is) and the table read from it, so the file and its
candidate are stored in one transaction; the backend has no multipart parser.
The body is bounded before it is decoded. In place of the workbook it may name
a file PRISM keeps: a Folder Pengadaan file (`drive_file`) or a stored upload
(`stored_file`, data-contracts §23.5). With a stored upload it may send only
the `sheet_id` the reading chose: the table is then taken from the reading of
that file (§22.7), as the reading answered it, and not sent again.
"""

import json
import unicodedata
import uuid
from functools import partial
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from app.core.database import SessionDep
from app.core.errors import ErrorResponse
from app.core.json_ingress import JSONLimitError, inspect_json
from app.modules.accounts.api.guard import CurrentAccount
from app.modules.bank_data_oe.application import workspace as oe_workspace
from app.modules.drive.application import service as drive
from app.modules.price_deviation.application import stored as price_deviation

from ..application import spreadsheets, stored
from ..application.workbooks import (
    exactly_one,
    names_one_table,
    read_table,
    workbook_file,
)
from ..contracts import DocumentError, DocumentRole
from ..domain.spreadsheet import Edit
from ..infrastructure.validation import (
    SPREADSHEET_TYPES,
    StructuralContentValidator,
    kept_extension,
    spreadsheet_kind,
)
from ..spreadsheet_contracts import Sheet
from .stored_router import (
    DocumentOut,
    KeptFileIn,
    SpreadsheetSummaryOut,
    StoredFileIn,
    base64_limit,
    document_json,
    read_bounded_body,
    spreadsheet_json,
)

router = APIRouter(
    tags=["dokumen"],
    responses={
        status: {"model": ErrorResponse} for status in (404, 409, 413, 415, 422, 503)
    },
)

# The table as JSON: thousands of rows with their cell addresses and styles.
SHEET_BYTES = 16 * 1024 * 1024
SHEET_TOKENS = 4_000_000
SHEET_DEPTH = 16

Revision = Annotated[int, Field(strict=True, ge=1)]


class ReplacesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: uuid.UUID
    expected_revision: Revision


class DriveFileIn(KeptFileIn):
    """A Folder Pengadaan file PRISM already keeps, and the SHA-256 of the
    bytes the browser read the table from."""


class SpreadsheetUploadIn(BaseModel):
    """`sheet` is the browser's `SpreadsheetSheet` of the chosen table, or
    `sheet_id` names it in the reading of a `stored_file`; exactly one of
    them. The workbook comes as `content` (base64), as `drive_file` when PRISM
    already keeps it from a Folder Pengadaan, or as `stored_file`; exactly one
    of them."""

    model_config = ConfigDict(extra="forbid")
    # OE or VENDOR_BID; another role is refused INVALID_DOCUMENT_ROLE.
    role: Annotated[str, Field(max_length=32)]
    # Rincian Penawaran only.
    vendor_id: uuid.UUID | None = None
    # Ganti OE only: the current OE and the revision the page saw.
    replaces: ReplacesIn | None = None
    filename: Annotated[str, Field(max_length=1024)]
    # The original .xlsx, .xlsm or .xls, base64.
    content: str | None = None
    drive_file: DriveFileIn | None = None
    stored_file: StoredFileIn | None = None
    sheet: Sheet | None = None
    # The `id` of a table of the reading (§22.1 `sheets`); with `stored_file` only.
    sheet_id: Annotated[str, Field(min_length=1, max_length=400)] | None = None


def _filename(value: str) -> str:
    if (
        not value.strip()
        or len(value) > 255
        or any(unicodedata.category(c) == "Cc" for c in value)
        or "/" in value
        or "\\" in value
    ):
        raise DocumentError("INVALID_DOCUMENT_FILENAME")
    return value


def _upload_limit(max_upload: int) -> int:
    return base64_limit(max_upload) + SHEET_BYTES + 64 * 1024


def _parse(body: bytes) -> tuple[SpreadsheetUploadIn, dict[str, Any] | None]:
    try:
        inspect_json(body, max_depth=SHEET_DEPTH, max_tokens=SHEET_TOKENS)
    except JSONLimitError as exc:
        raise DocumentError(exc.code, exc.status) from exc
    try:
        upload = SpreadsheetUploadIn.model_validate_json(body)
    except ValidationError as exc:
        # Shape only: the browser's reading is trusted in stage 1.
        raise DocumentError("INVALID_SHEET") from exc
    # Kept exactly as the browser sent it, once its shape is known to be right.
    return upload, json.loads(body).get("sheet")


@router.post(
    "/procurements/{procurement_id}/spreadsheets",
    status_code=201,
    response_model=DocumentOut,
)
async def upload_spreadsheet(
    procurement_id: uuid.UUID,
    request: Request,
    db: SessionDep,
    account: CurrentAccount,
) -> dict:
    """Uploads an OE or a Rincian Penawaran workbook with the table read
    from it. A second OE needs `replaces`; a newer Rincian Penawaran
    replaces the Vendor's older one."""
    settings = request.app.state.settings
    body = await read_bounded_body(
        request, _upload_limit(settings.max_spreadsheet_bytes)
    )
    upload, sheet = await run_in_threadpool(_parse, body)
    if upload.role not in (DocumentRole.OE, DocumentRole.VENDOR_BID):
        raise DocumentError("INVALID_DOCUMENT_ROLE")
    name = _filename(upload.filename)
    extension, _ = spreadsheet_kind(name)
    if not exactly_one(
        upload.content, upload.drive_file, upload.stored_file
    ) or not names_one_table(upload.sheet, upload.sheet_id, upload.stored_file):
        raise DocumentError("INVALID_SHEET")
    role = DocumentRole(upload.role)
    replaces = upload.replaces
    database = request.app.state.database
    files = request.app.state.original_files

    def refuse_early() -> None:
        # Refusals that need no file, in a short transaction: no connection
        # waits on a reading, and a save that will be refused is not read.
        with database.transaction() as early:
            if role == DocumentRole.OE:
                # Uploaded or from a Folder Pengadaan: closed while OE
                # Workspace has a Draft.
                oe_workspace.require_no_draft(early, procurement_id)
            if upload.stored_file is not None:
                spreadsheets.check_upload(
                    early,
                    procurement_id,
                    role,
                    upload.vendor_id,
                    replaces.document_id if replaces else None,
                    replaces.expected_revision if replaces else None,
                )

    def read_drive_file(drive_file: DriveFileIn) -> tuple[str, bytes]:
        with database.transaction() as kept:
            return drive.stored_for_upload(
                kept, files, procurement_id, drive_file.id, drive_file.sha256
            )

    if role == DocumentRole.OE or upload.stored_file is not None:
        await run_in_threadpool(refuse_early)
    extension, content = await workbook_file(
        request.app.state.stored_uploads,
        account,
        extension=extension,
        content=upload.content,
        stored_file=upload.stored_file,
        read_drive_file=None
        if upload.drive_file is None
        else partial(read_drive_file, upload.drive_file),
    )
    if upload.sheet_id is not None:
        sheet = await read_table(
            request.app.state.spreadsheet_reader, content, name, role, upload.sheet_id
        )
    if role == DocumentRole.OE:
        # Again where the file is stored: a Draft may have started meanwhile.
        await run_in_threadpool(oe_workspace.require_no_draft, db, procurement_id)
    if len(content) > settings.max_spreadsheet_bytes:
        raise DocumentError("DOCUMENT_TOO_LARGE", 413)
    await run_in_threadpool(StructuralContentValidator().validate, content, extension)
    # Kept as what it is, whatever its name says.
    extension = kept_extension(content, extension)
    content_type = SPREADSHEET_TYPES[extension]
    document_id = await run_in_threadpool(
        spreadsheets.upload,
        db,
        account,
        request.app.state.original_files,
        spreadsheets.NewSpreadsheet(
            procurement_id=procurement_id,
            role=role,
            vendor_id=upload.vendor_id,
            filename=name,
            extension=extension,
            content_type=content_type,
            content=content,
            sheet=sheet,
            replaces=replaces.document_id if replaces else None,
            replaces_revision=replaces.expected_revision if replaces else None,
        ),
    )
    # A file of a Drive review batch is saved: its batch item is done with it.
    await run_in_threadpool(drive.attach_document, db, procurement_id, document_id)
    return document_json(stored.get_document(db, procurement_id, document_id))


class EditIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # As read by the browser, without the document prefix the page adds.
    row_id: Annotated[str, Field(max_length=400)]
    field: Literal["description", "material", "services", "combined"]
    # Decimal text or null for a figure; text for a description.
    value: Annotated[str, Field(max_length=20_000)] | None


class EditOut(BaseModel):
    row_id: str
    field: str
    value: str | None


class SpreadsheetTableOut(SpreadsheetSummaryOut):
    """The table as the browser read it, and as reviewed (null until first
    confirmed): the candidate with every cell the Evaluator changed."""

    candidate: dict[str, Any]
    reviewed: dict[str, Any] | None
    edits: list[EditOut]


class ConfirmSpreadsheetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: Revision
    edits: Annotated[list[EditIn], Field(max_length=60_000)]
    acknowledged: bool


DOCUMENT = "/procurements/{procurement_id}/documents/{document_id}"


@router.get(DOCUMENT + "/spreadsheet", response_model=SpreadsheetTableOut)
def read_spreadsheet(
    procurement_id: uuid.UUID, document_id: uuid.UUID, db: SessionDep
) -> dict:
    table = spreadsheets.get_table(db, procurement_id, document_id)
    return {
        **spreadsheet_json(table.summary),
        "candidate": table.candidate,
        "reviewed": table.reviewed,
        "edits": [
            {"row_id": e.row_id, "field": e.field, "value": e.value}
            for e in table.edits
        ],
    }


@router.post(DOCUMENT + "/spreadsheet/confirmation", response_model=DocumentOut)
def confirm_spreadsheet(
    procurement_id: uuid.UUID,
    document_id: uuid.UUID,
    body: ConfirmSpreadsheetIn,
    db: SessionDep,
    account: CurrentAccount,
) -> dict:
    """Saves the changed cells and confirms the table, as the page's Simpan
    and its confirmation on leaving. Without changes, a confirmed table stays
    as it is."""
    spreadsheets.confirm(
        db,
        account,
        procurement_id,
        document_id,
        body.expected_revision,
        [Edit(e.row_id, e.field, e.value) for e in body.edits],
        body.acknowledged,
    )
    # Harga Timpang follows its confirmed sources in the same transaction.
    price_deviation.recalculate(db, account, procurement_id)
    return document_json(stored.get_document(db, procurement_id, document_id))
