"""OE and Rincian Penawaran of a Pengadaan, kept with their table.

Stage 1 of the spreadsheet reader (spec decision 12): the browser reads the
XLSX; the original file and the table it read arrive together. The file goes
to permanent storage, the table is kept as read as the candidate
(`extraction_candidates`, provider `browser`), and a review starts at revision
1. Saving and confirming is one command, as on the page; it writes the
confirmed rows with NUMERIC figures. The rules are the frontend's
(`local/documents/owner-estimate.ts`, `offer-spreadsheet.ts`, `documents.ts`).
Every command records its Aktivitas with the actor from the session.
"""

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.revisions import STALE_REVISION, require_revision
from app.modules.accounts.application.models import Account
from app.modules.activity.application import service as activity
from app.modules.procurement.application import service as procurement

from ..contracts import DocumentError, DocumentRole
from ..domain import spreadsheet as rules
from ..domain.spreadsheet import Edit, SpreadsheetRuleError
from ..infrastructure.original_files import original_key
from ..infrastructure.tables import (
    ConfirmedSpreadsheetRow,
    DocumentRow,
    ExtractionCandidateRow,
    SpreadsheetReviewRow,
)
from .ports import OriginalFiles, StorageUnavailable

SPREADSHEET_ROLES = (DocumentRole.OE, DocumentRole.VENDOR_BID)
READER = "browser"


@dataclass(frozen=True)
class Actor:
    account_id: uuid.UUID
    name: str


@dataclass(frozen=True)
class Summary:
    """What the document list carries: the review without its rows."""

    revision: int
    status: str
    acknowledged: bool
    sheet_id: str
    sheet_name: str
    row_count: int
    # The source warnings of the reading, which need acknowledging.
    warnings: tuple[str, ...]
    updated_at: datetime
    updated_by: Actor
    confirmed_at: datetime | None
    confirmed_by: Actor | None


@dataclass(frozen=True)
class Table:
    summary: Summary
    # As the browser read it.
    candidate: dict[str, Any]
    # The candidate with the Evaluator's changes; None until first confirmed.
    reviewed: dict[str, Any] | None
    edits: tuple[Edit, ...]


@dataclass(frozen=True)
class NewSpreadsheet:
    procurement_id: uuid.UUID
    role: DocumentRole
    vendor_id: uuid.UUID | None
    filename: str
    # `xlsx`, `xlsm` or `xls`, and its content type: the file is kept as it is.
    extension: str
    content_type: str
    content: bytes
    # The browser's reading of the chosen table, already shape-checked.
    sheet: dict[str, Any]
    # Ganti OE: the current OE and its revision, as the page saw them.
    replaces: uuid.UUID | None = None
    replaces_revision: int | None = None


def _current_of(db: Session, *conditions) -> DocumentRow | None:
    return db.scalar(
        select(DocumentRow).where(
            *conditions,
            DocumentRow.superseded_by_id.is_(None),
            DocumentRow.removed_at.is_(None),
        )
    )


def _review_of(db: Session, document_id: uuid.UUID, *, lock=False):
    row = db.get(SpreadsheetReviewRow, document_id, with_for_update=lock)
    if row is None:  # every spreadsheet upload creates its review
        raise DocumentError("RESOURCE_NOT_FOUND", 404)
    return row


def check_upload(
    db: Session,
    procurement_id: uuid.UUID,
    role: DocumentRole,
    vendor_id: uuid.UUID | None,
    replaces: uuid.UUID | None,
    replaces_revision: int | None,
) -> None:
    """The refusals of `upload` that need no file: an unknown Pengadaan or
    Vendor, a second OE without `replaces`, a stale `replaces`. A save that
    reads its file first runs them before the reading, in a short
    transaction; `upload` runs them again."""
    _place(db, procurement_id, role, vendor_id, replaces, replaces_revision)


def _place(
    db: Session,
    procurement_id: uuid.UUID,
    role: DocumentRole,
    vendor_id: uuid.UUID | None,
    replaces: uuid.UUID | None,
    replaces_revision: int | None,
) -> tuple[DocumentRow | None, uuid.UUID | None]:
    """The document a new upload supersedes, and its Vendor's id."""
    if role not in SPREADSHEET_ROLES:
        raise DocumentError("INVALID_DOCUMENT_ROLE")
    # The Pengadaan first, as every command that may go on to its documents.
    procurement.require_procurement(db, procurement_id, lock=True)
    if role == DocumentRole.OE:
        if vendor_id is not None:
            raise DocumentError("INVALID_DOCUMENT_ROLE")
        current = _current_of(
            db,
            DocumentRow.procurement_id == procurement_id,
            DocumentRow.role == DocumentRole.OE,
        )
        if current is not None and replaces is None:
            raise DocumentError("OWNER_ESTIMATE_EXISTS", 409)
        if replaces is not None and (
            current is None
            or current.id != replaces
            or _review_of(db, current.id).revision != replaces_revision
        ):
            # The page chose to replace an OE that has changed since.
            raise DocumentError(STALE_REVISION, 409)
        return current, None
    if vendor_id is None or replaces is not None:
        raise DocumentError("INVALID_DOCUMENT_ROLE")
    vendor_id = procurement.lock_vendor(db, procurement_id, vendor_id).id
    # A newer Rincian Penawaran of the Vendor replaces the older one.
    current = _current_of(
        db,
        DocumentRow.vendor_id == vendor_id,
        DocumentRow.role == DocumentRole.VENDOR_BID,
    )
    return current, vendor_id


def upload(
    db: Session, account: Account, files: OriginalFiles, new: NewSpreadsheet
) -> uuid.UUID:
    """Stores the file, its table and a review at revision 1; returns the id."""
    current, vendor_id = _place(
        db,
        new.procurement_id,
        new.role,
        new.vendor_id,
        new.replaces,
        new.replaces_revision,
    )

    document_id = uuid.uuid4()
    key = original_key(document_id, new.extension)
    try:
        # Written before the rows: a failed commit leaves an unreferenced file,
        # never a row without its file.
        files.put(key, new.content, new.content_type)
    except StorageUnavailable as exc:
        raise DocumentError("DOCUMENT_STORAGE_FAILED", 503) from exc
    if current is not None:
        current.superseded_by_id = document_id
        db.flush()
    db.add(
        DocumentRow(
            id=document_id,
            procurement_id=new.procurement_id,
            vendor_id=vendor_id,
            role=new.role,
            original_filename=new.filename,
            content_type=new.content_type,
            byte_size=len(new.content),
            sha256=hashlib.sha256(new.content).hexdigest(),
            storage_key=key,
            uploaded_by_account_id=account.id,
            uploaded_by_name=account.name,
        )
    )
    db.flush()
    candidate = ExtractionCandidateRow(
        document_id=document_id,
        provider=READER,
        status="EXTRACTED",
        candidate=new.sheet,
        warnings=list(new.sheet["warnings"]),
    )
    db.add(candidate)
    db.flush()
    db.add(
        SpreadsheetReviewRow(
            document_id=document_id,
            candidate_id=candidate.id,
            sheet_id=new.sheet["id"],
            sheet_name=new.sheet["name"],
            row_count=len(new.sheet["rows"]),
            revision=1,
            status="REVIEW_REQUIRED",
            acknowledged=False,
            edits=[],
            updated_by_account_id=account.id,
            updated_by_name=account.name,
        )
    )
    db.flush()
    waiting = (
        "menunggu pemeriksaan"
        if new.role == DocumentRole.OE
        else "menunggu pemeriksaan dokumen"
    )
    activity.record(
        db,
        account,
        module="PRICE_DEVIATION",
        type="UPLOADED",
        summary=(
            f"{new.filename} menggantikan {current.original_filename}; {waiting}"
            if current is not None
            else f"{new.filename} selesai dibaca; {waiting}"
        ),
        procurement_id=new.procurement_id,
        details={
            "document_id": str(document_id),
            **({"vendor_id": str(vendor_id)} if vendor_id else {}),
            **({"replaces": str(current.id)} if current is not None else {}),
        },
    )
    return document_id


def _summary(row: SpreadsheetReviewRow, warnings: list[str]) -> Summary:
    return Summary(
        revision=row.revision,
        status=row.status,
        acknowledged=row.acknowledged,
        sheet_id=row.sheet_id,
        sheet_name=row.sheet_name,
        row_count=row.row_count,
        warnings=tuple(warnings),
        updated_at=row.updated_at,
        updated_by=Actor(row.updated_by_account_id, row.updated_by_name),
        confirmed_at=row.confirmed_at,
        confirmed_by=None
        if row.confirmed_by_account_id is None or row.confirmed_by_name is None
        else Actor(row.confirmed_by_account_id, row.confirmed_by_name),
    )


def summaries_of(
    db: Session, document_ids: list[uuid.UUID]
) -> dict[uuid.UUID, Summary]:
    """Reviews of these documents, without loading their tables."""
    if not document_ids:
        return {}
    found = db.execute(
        select(SpreadsheetReviewRow, ExtractionCandidateRow.warnings)
        .join(
            ExtractionCandidateRow,
            ExtractionCandidateRow.id == SpreadsheetReviewRow.candidate_id,
        )
        .where(SpreadsheetReviewRow.document_id.in_(document_ids))
    )
    return {row.document_id: _summary(row, warnings) for row, warnings in found}


def _edits(row: SpreadsheetReviewRow) -> list[Edit]:
    return [Edit(e["row_id"], e["field"], e["value"]) for e in row.edits]


def _document(
    db: Session, procurement_id: uuid.UUID, document_id: uuid.UUID, *, lock=False
) -> DocumentRow:
    if lock:
        procurement.require_procurement(db, procurement_id, lock=True)
    else:
        procurement.require_procurement(db, procurement_id)
    row = db.get(DocumentRow, document_id, with_for_update=lock)
    if (
        row is None
        or row.procurement_id != procurement_id
        or row.role not in SPREADSHEET_ROLES
    ):
        raise DocumentError("RESOURCE_NOT_FOUND", 404)
    return row


def get_table(db: Session, procurement_id: uuid.UUID, document_id: uuid.UUID) -> Table:
    """The table as read and as reviewed. Replaced and removed documents too."""
    _document(db, procurement_id, document_id)
    review = _review_of(db, document_id)
    candidate = db.get_one(ExtractionCandidateRow, review.candidate_id)
    assert candidate.candidate is not None
    edits = _edits(review)
    return Table(
        summary=_summary(review, candidate.warnings),
        candidate=candidate.candidate,
        reviewed=rules.apply_edits(candidate.candidate, edits)
        if review.status == "CONFIRMED"
        else None,
        edits=tuple(edits),
    )


def _current(document: DocumentRow) -> None:
    if document.removed_at is not None:
        raise DocumentError("DOCUMENT_REMOVED", 409)
    if document.superseded_by_id is not None:
        raise DocumentError("DOCUMENT_REPLACED", 409)


def _text(cell: dict[str, Any] | None) -> str | None:
    if not cell or cell.get("state") != "VALUE":
        return None
    return cell.get("value")


def _confirmed_rows(
    document_id: uuid.UUID, revision: int, sheet: dict[str, Any]
) -> list[ConfirmedSpreadsheetRow]:
    rows = []
    for position, row in enumerate(sheet["rows"]):
        unit_price = row.get("unitPrice") or {}
        rows.append(
            ConfirmedSpreadsheetRow(
                document_id=document_id,
                position=position,
                revision=revision,
                row_id=row["id"],
                source_row=row["sourceRow"],
                parent_row_id=row.get("parentId"),
                level=row["level"],
                number=row["number"],
                kind=row["kind"],
                scope=row["scope"],
                description=row["description"],
                unit=_text(row.get("unit")),
                volume=rules.amount(row.get("volume")),
                unit_price_material=rules.amount(unit_price.get("material")),
                unit_price_services=rules.amount(unit_price.get("services")),
                material=rules.amount(row.get("material")),
                services=rules.amount(row.get("services")),
                combined=rules.amount(row.get("combined")),
            )
        )
    return rows


def confirm(
    db: Session,
    account: Account,
    procurement_id: uuid.UUID,
    document_id: uuid.UUID,
    expected_revision: int,
    edits: list[Edit],
    acknowledged: bool,
) -> bool:
    """Saves the Evaluator's changes and confirms the table. `False` when the
    table was already confirmed and nothing changed."""
    document = _document(db, procurement_id, document_id, lock=True)
    _current(document)
    review = _review_of(db, document_id, lock=True)
    require_revision(review.revision, expected_revision)
    candidate = db.get_one(ExtractionCandidateRow, review.candidate_id)
    assert candidate.candidate is not None
    stored = _edits(review)
    try:
        baseline = rules.apply_edits(candidate.candidate, stored)
        reviewed = rules.apply_edits(baseline, edits)
    except SpreadsheetRuleError as exc:
        raise DocumentError(exc.code) from exc
    if rules.unresolved(reviewed):
        raise DocumentError(
            "OE_UNRESOLVED"
            if document.role == DocumentRole.OE
            else "SPREADSHEET_UNRESOLVED"
        )
    if candidate.warnings and not acknowledged:
        raise DocumentError("WARNING_REQUIRED")
    if not edits and review.status == "CONFIRMED":
        return False
    now = datetime.now(UTC)
    review.edits = [
        {"row_id": e.row_id, "field": e.field, "value": e.value}
        for e in rules.merged_edits(stored, edits)
    ]
    review.status = "CONFIRMED"
    review.acknowledged = acknowledged
    review.revision += 1
    review.updated_at = now
    review.updated_by_account_id = account.id
    review.updated_by_name = account.name
    review.confirmed_at = now
    review.confirmed_by_account_id = account.id
    review.confirmed_by_name = account.name
    db.execute(
        delete(ConfirmedSpreadsheetRow).where(
            ConfirmedSpreadsheetRow.document_id == document_id
        )
    )
    db.add_all(_confirmed_rows(document_id, review.revision, reviewed))
    db.flush()
    name = document.original_filename
    activity.record(
        db,
        account,
        module="PRICE_DEVIATION",
        type="CONFIRMED",
        summary=f"{name} disimpan dan dikonfirmasi"
        if document.role == DocumentRole.OE
        else f"Spreadsheet {name} disimpan dan dikonfirmasi",
        procurement_id=procurement_id,
        details={
            "document_id": str(document_id),
            "revision": review.revision,
            # The cells the Evaluator corrected in this save.
            "corrected": [{"row_id": e.row_id, "field": e.field} for e in edits],
        },
    )
    return True


def remove(
    db: Session,
    account: Account,
    procurement_id: uuid.UUID,
    document_id: uuid.UUID,
    expected_revision: int,
) -> None:
    """Marks the OE or Rincian Penawaran removed; file, table and review stay."""
    document = _document(db, procurement_id, document_id, lock=True)
    _current(document)
    review = _review_of(db, document_id, lock=True)
    require_revision(review.revision, expected_revision)
    document.removed_at = datetime.now(UTC)
    document.removed_by_account_id = account.id
    document.removed_by_name = account.name
    db.flush()
    activity.record(
        db,
        account,
        module="PRICE_DEVIATION",
        type="REMOVED",
        summary=f"{document.original_filename} dihapus dari pengadaan"
        if document.role == DocumentRole.OE
        else f"{document.original_filename} dihapus dari vendor",
        procurement_id=procurement_id,
        details={
            "document_id": str(document_id),
            **({"vendor_id": str(document.vendor_id)} if document.vendor_id else {}),
        },
    )
