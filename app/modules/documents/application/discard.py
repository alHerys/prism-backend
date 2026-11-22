"""Discarding an upload the Evaluator never confirmed (Hery, 22 November 2026).

An upload is stored as soon as it arrives, as a candidate waiting for review.
Leaving its review screen asks whether to keep it as a draft or discard it.
Discarding deletes it completely: its rows here and, once the transaction is
committed, its original file. A document that was ever confirmed is never
discarded; it keeps the removal rules (marked removed, file kept).
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import delete, update
from sqlalchemy.orm import Session

from app.core.revisions import require_revision
from app.modules.accounts.application.models import Account
from app.modules.activity.application import service as activity
from app.modules.procurement.application import service as procurement

from ..contracts import DocumentError, DocumentRole
from ..infrastructure.tables import (
    DocumentRow,
    ExtractionCandidateRow,
    FormA5ReviewRow,
    SpreadsheetReviewRow,
)


@dataclass(frozen=True)
class Discarded:
    role: str
    # Deleted from storage by the caller once the deletion is committed.
    storage_key: str


def discard_upload(
    db: Session,
    account: Account,
    procurement_id: uuid.UUID,
    document_id: uuid.UUID,
    expected_revision: int,
) -> Discarded:
    # The Pengadaan first, as every document command: HEA may be recalculated after.
    procurement.require_procurement(db, procurement_id, lock=True)
    document = db.get(DocumentRow, document_id, with_for_update=True)
    if document is None or document.procurement_id != procurement_id:
        raise DocumentError("RESOURCE_NOT_FOUND", 404)
    if document.removed_at is not None:
        raise DocumentError("DOCUMENT_REMOVED", 409)
    if document.superseded_by_id is not None:
        raise DocumentError("DOCUMENT_REPLACED", 409)
    if document.role == DocumentRole.FORM_A5:
        review = db.get(FormA5ReviewRow, document_id, with_for_update=True)
        revision, status = (
            (review.revision, review.status) if review else (1, "REVIEW_REQUIRED")
        )
        module = "HEA"
    else:
        sheet = db.get(SpreadsheetReviewRow, document_id, with_for_update=True)
        if sheet is None:
            raise DocumentError("RESOURCE_NOT_FOUND", 404)
        revision, status = sheet.revision, sheet.status
        module = "PRICE_DEVIATION"
    require_revision(revision, expected_revision)
    # A correction sends a confirmed Form A5 back to review, so the history,
    # not the status alone, tells whether it was ever confirmed.
    if status == "CONFIRMED" or activity.mentions_document(
        db, procurement_id, "CONFIRMED", document_id
    ):
        raise DocumentError("DOCUMENT_CONFIRMED", 409)

    # Children first; the review tables cascade to their lines and rows.
    db.execute(
        delete(FormA5ReviewRow).where(FormA5ReviewRow.document_id == document_id)
    )
    db.execute(
        delete(SpreadsheetReviewRow).where(
            SpreadsheetReviewRow.document_id == document_id
        )
    )
    db.execute(
        delete(ExtractionCandidateRow).where(
            ExtractionCandidateRow.document_id == document_id
        )
    )
    name, role, key, vendor_id = (
        document.original_filename,
        document.role,
        document.storage_key,
        document.vendor_id,
    )
    # A replacing upload gives the document it replaced back its place. The
    # foreign key refuses deleting the upload while that one still names it,
    # and only one Form A5 or OE may be current: the upload leaves the current
    # ones first, marked removed for the moment.
    document.removed_at = datetime.now(UTC)
    document.removed_by_account_id = account.id
    document.removed_by_name = account.name
    db.flush()
    db.execute(
        update(DocumentRow)
        .where(DocumentRow.superseded_by_id == document_id)
        .values(superseded_by_id=None)
    )
    db.delete(document)
    db.flush()
    activity.record(
        db,
        account,
        module=module,
        type="REMOVED",
        summary=f"{name} dibuang",
        procurement_id=procurement_id,
        details={
            "document_id": str(document_id),
            "discarded": True,
            **({"vendor_id": str(vendor_id)} if vendor_id else {}),
        },
    )
    return Discarded(role=role, storage_key=key)
