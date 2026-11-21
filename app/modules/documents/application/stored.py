"""Documents kept in PostgreSQL with their original file in permanent storage.

The owner of a document is checked against the Pengadaan and Vendor tables.
Uploading never depends on extraction: the caller runs the extraction first and
hands over its result, which is stored as a candidate whatever its outcome.
"""

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.revisions import STALE_REVISION
from app.modules.accounts.application.models import Account
from app.modules.activity.application import service as activity
from app.modules.extraction.contracts import ExtractionResult
from app.modules.procurement.application import service as procurement

from ..contracts import DocumentError, DocumentRole
from ..infrastructure.original_files import original_key
from ..infrastructure.tables import DocumentRow, ExtractionCandidateRow
from . import review as reviews
from . import spreadsheets
from .ports import OriginalFiles, StorageUnavailable


@dataclass(frozen=True)
class Uploader:
    account_id: uuid.UUID
    name: str


@dataclass(frozen=True)
class Extraction:
    provider: str
    status: str
    candidate: dict[str, Any] | None
    warnings: tuple[str, ...]
    failure_code: str | None
    created_at: datetime


@dataclass(frozen=True)
class StoredDocument:
    id: uuid.UUID
    procurement_id: uuid.UUID
    vendor_id: uuid.UUID | None
    role: str
    original_filename: str
    content_type: str
    byte_size: int
    sha256: str
    uploaded_at: datetime
    uploaded_by: Uploader
    superseded_by: uuid.UUID | None
    removed_at: datetime | None
    extraction: Extraction | None
    # Form A5 only; None where the caller does not need it.
    review: reviews.Review | None = None
    # OE and Rincian Penawaran only: their review, without the table.
    spreadsheet: spreadsheets.Summary | None = None


@dataclass(frozen=True)
class NewUpload:
    procurement_id: uuid.UUID
    vendor_id: uuid.UUID | None
    role: DocumentRole
    filename: str
    content_type: str
    extension: str
    content: bytes
    # The current Form A5 of the Vendor this upload replaces, as the page saw it.
    replaces: uuid.UUID | None = None


def _extraction(row: ExtractionCandidateRow | None) -> Extraction | None:
    if row is None:
        return None
    return Extraction(
        provider=row.provider,
        status=row.status,
        candidate=row.candidate,
        warnings=tuple(row.warnings),
        failure_code=row.failure_code,
        created_at=row.created_at,
    )


def _document(
    row: DocumentRow,
    extraction: ExtractionCandidateRow | None,
    review: reviews.Review | None = None,
    spreadsheet: spreadsheets.Summary | None = None,
) -> StoredDocument:
    return StoredDocument(
        id=row.id,
        procurement_id=row.procurement_id,
        vendor_id=row.vendor_id,
        role=row.role,
        original_filename=row.original_filename,
        content_type=row.content_type,
        byte_size=row.byte_size,
        sha256=row.sha256,
        uploaded_at=row.uploaded_at,
        uploaded_by=Uploader(row.uploaded_by_account_id, row.uploaded_by_name),
        superseded_by=row.superseded_by_id,
        removed_at=row.removed_at,
        extraction=_extraction(extraction),
        review=review,
        spreadsheet=spreadsheet,
    )


def upload(
    db: Session,
    account: Account,
    files: OriginalFiles,
    upload: NewUpload,
    extraction: ExtractionResult,
) -> StoredDocument:
    if upload.role != DocumentRole.FORM_A5 or upload.extension != "pdf":
        # OE and Rincian Penawaran are stored by a later module.
        raise DocumentError("INVALID_DOCUMENT_ROLE")
    if upload.vendor_id is None:
        raise DocumentError("INVALID_DOCUMENT_ROLE")
    vendor = procurement.lock_vendor(db, upload.procurement_id, upload.vendor_id)
    current = db.scalar(
        select(DocumentRow).where(
            DocumentRow.vendor_id == vendor.id,
            DocumentRow.role == DocumentRole.FORM_A5,
            DocumentRow.superseded_by_id.is_(None),
            DocumentRow.removed_at.is_(None),
        )
    )
    if current is not None and upload.replaces is None:
        raise DocumentError("FORM_A5_EXISTS", 409)
    if upload.replaces is not None and (
        current is None or current.id != upload.replaces
    ):
        # The page chose to replace a Form A5 that is no longer the current one.
        raise DocumentError(STALE_REVISION, 409)
    sha256 = hashlib.sha256(upload.content).hexdigest()
    same_file = select(DocumentRow.id).where(
        DocumentRow.procurement_id == upload.procurement_id,
        DocumentRow.sha256 == sha256,
        DocumentRow.superseded_by_id.is_(None),
        DocumentRow.removed_at.is_(None),
    )
    if current is not None:
        same_file = same_file.where(DocumentRow.id != current.id)
    identical = db.scalar(same_file.limit(1))
    if identical is not None:
        raise DocumentError("DUPLICATE_DOCUMENT", 409)

    document_id = uuid.uuid4()
    key = original_key(document_id, upload.extension)
    try:
        # Written before the rows: a failed commit leaves an unreferenced file,
        # never a row without its file.
        files.put(key, upload.content, upload.content_type)
    except StorageUnavailable as exc:
        raise DocumentError("DOCUMENT_STORAGE_FAILED", 503) from exc
    if current is not None:
        current.superseded_by_id = document_id
        db.flush()
    row = DocumentRow(
        id=document_id,
        procurement_id=upload.procurement_id,
        vendor_id=vendor.id,
        role=upload.role,
        original_filename=upload.filename,
        content_type=upload.content_type,
        byte_size=len(upload.content),
        sha256=sha256,
        storage_key=key,
        uploaded_by_account_id=account.id,
        uploaded_by_name=account.name,
    )
    db.add(row)
    db.flush()
    candidate = ExtractionCandidateRow(
        document_id=document_id,
        provider=extraction.provider,
        status=extraction.status,
        candidate=(
            extraction.candidate.model_dump(mode="json")
            if extraction.candidate is not None
            else None
        ),
        warnings=list(extraction.warnings),
        failure_code=extraction.failure_code,
    )
    db.add(candidate)
    db.flush()
    reviews.create_review(db, account, document_id, candidate)
    summary = (
        f"{upload.filename} menggantikan {current.original_filename}"
        if current is not None
        else f"{upload.filename} selesai dibaca"
        if extraction.status == "EXTRACTED"
        else f"{upload.filename} diunggah"
    )
    activity.record(
        db,
        account,
        module="HEA",
        type="UPLOADED",
        summary=summary,
        procurement_id=upload.procurement_id,
        details={"document_id": str(document_id), "vendor_id": str(vendor.id)},
    )
    db.refresh(row)
    db.refresh(candidate)
    return _document(row, candidate, reviews.reviews_of(db, [row.id])[row.id])


def list_documents(
    db: Session, procurement_id: uuid.UUID | None = None
) -> list[StoredDocument]:
    """Oldest first, including replaced and removed documents, which the pages
    still need to trace earlier results."""
    query = select(DocumentRow).order_by(DocumentRow.uploaded_at, DocumentRow.id)
    if procurement_id is not None:
        procurement.require_procurement(db, procurement_id)
        query = query.where(DocumentRow.procurement_id == procurement_id)
    rows = list(db.scalars(query))
    form_a5 = [r.id for r in rows if r.role == DocumentRole.FORM_A5]
    latest: dict[uuid.UUID, ExtractionCandidateRow] = {}
    if form_a5:
        # A spreadsheet's candidate is its whole table: read per document.
        for candidate in db.scalars(
            select(ExtractionCandidateRow)
            .where(ExtractionCandidateRow.document_id.in_(form_a5))
            .order_by(ExtractionCandidateRow.created_at, ExtractionCandidateRow.id)
        ):
            latest[candidate.document_id] = candidate
    found = reviews.reviews_of(db, form_a5)
    tables = spreadsheets.summaries_of(
        db, [r.id for r in rows if r.role != DocumentRole.FORM_A5]
    )
    return [
        _document(row, latest.get(row.id), found.get(row.id), tables.get(row.id))
        for row in rows
    ]


def get_document(
    db: Session, procurement_id: uuid.UUID, document_id: uuid.UUID
) -> StoredDocument:
    """One document with its latest candidate and its review. An OE or
    Rincian Penawaran comes with its review only; its table is read apart."""
    procurement.require_procurement(db, procurement_id)
    row = db.get(DocumentRow, document_id)
    if row is None or row.procurement_id != procurement_id:
        raise DocumentError("RESOURCE_NOT_FOUND", 404)
    if row.role != DocumentRole.FORM_A5:
        return _document(
            row, None, None, spreadsheets.summaries_of(db, [row.id]).get(row.id)
        )
    candidate = db.scalar(
        select(ExtractionCandidateRow)
        .where(ExtractionCandidateRow.document_id == document_id)
        .order_by(
            ExtractionCandidateRow.created_at.desc(), ExtractionCandidateRow.id.desc()
        )
        .limit(1)
    )
    return _document(row, candidate, reviews.reviews_of(db, [row.id])[row.id])


def read_original(
    db: Session,
    files: OriginalFiles,
    procurement_id: uuid.UUID,
    document_id: uuid.UUID,
) -> tuple[StoredDocument, bytes]:
    """The original bytes, checked against the size and hash recorded at upload.
    Replaced and removed documents stay readable."""
    procurement.require_procurement(db, procurement_id)
    row = db.get(DocumentRow, document_id)
    if row is None or row.procurement_id != procurement_id:
        raise DocumentError("RESOURCE_NOT_FOUND", 404)
    try:
        content = files.get(row.storage_key, row.byte_size)
    except StorageUnavailable as exc:
        raise DocumentError("DOCUMENT_CONTENT_UNAVAILABLE", 409) from exc
    if (
        len(content) != row.byte_size
        or hashlib.sha256(content).hexdigest() != row.sha256
    ):
        raise DocumentError("DOCUMENT_CONTENT_INTEGRITY_FAILED", 409)
    return _document(row, None), content


def role_of(db: Session, procurement_id: uuid.UUID, document_id: uuid.UUID) -> str:
    """The role of a document of this Pengadaan; it never changes."""
    procurement.require_procurement(db, procurement_id)
    row = db.get(DocumentRow, document_id)
    if row is None or row.procurement_id != procurement_id:
        raise DocumentError("RESOURCE_NOT_FOUND", 404)
    return row.role
