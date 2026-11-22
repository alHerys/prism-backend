"""Hasil Evaluasi Harga Timpang, calculated on the server and kept in PostgreSQL.

The server calculates as soon as both sources are confirmed, in the
transaction of the confirmation (as HEA does after a Form A5): confirming the
OE brings every Vendor with a confirmed Rincian Penawaran up to date;
confirming a Rincian Penawaran brings its Vendor up to date. The inputs are
the confirmed rows in `spreadsheet_rows` of the current (not replaced, not
removed) OE and Rincian Penawaran, at their review revisions. The same inputs
as the Vendor's latest result record nothing new.

A result never changes afterwards; correcting a source later gives a new one.
"Dihitung oleh" is the signed in Akun that confirmed.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.accounts.application.models import Account
from app.modules.activity.application import service as activity
from app.modules.documents.infrastructure.tables import (
    ConfirmedSpreadsheetRow,
    DocumentRow,
    SpreadsheetReviewRow,
)
from app.modules.procurement.infrastructure.tables import ProcurementRow, VendorRow

from ..domain.stored_calculation import (
    PAIRING_RULE,
    POLICY,
    Line,
    calculate,
)
from ..infrastructure.tables import PriceDeviationEvaluationRow


class PriceResultError(Exception):
    """A refused Harga Timpang request."""

    def __init__(self, code: str, status: int = 422):
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Source:
    document: DocumentRow
    review: SpreadsheetReviewRow


def _procurement(db: Session, procurement_id: uuid.UUID, *, lock: bool = False):
    row = db.get(ProcurementRow, procurement_id, with_for_update=lock)
    if row is None:
        raise PriceResultError("PROCUREMENT_NOT_FOUND", 404)
    return row


def _confirmed(db: Session, procurement_id: uuid.UUID, role: str) -> list[Source]:
    rows = db.execute(
        select(DocumentRow, SpreadsheetReviewRow)
        .join(
            SpreadsheetReviewRow,
            SpreadsheetReviewRow.document_id == DocumentRow.id,
        )
        .where(
            DocumentRow.procurement_id == procurement_id,
            DocumentRow.role == role,
            DocumentRow.removed_at.is_(None),
            DocumentRow.superseded_by_id.is_(None),
            SpreadsheetReviewRow.status == "CONFIRMED",
        )
        .order_by(DocumentRow.uploaded_at, DocumentRow.id)
    ).all()
    return [Source(document, review) for document, review in rows]


def _lines(db: Session, source: Source) -> list[Line]:
    rows = db.scalars(
        select(ConfirmedSpreadsheetRow)
        .where(
            ConfirmedSpreadsheetRow.document_id == source.document.id,
            ConfirmedSpreadsheetRow.revision == source.review.revision,
        )
        .order_by(ConfirmedSpreadsheetRow.position)
    )
    return [
        Line(
            row_id=row.row_id,
            source_row=row.source_row,
            parent_row_id=row.parent_row_id,
            level=row.level,
            number=row.number,
            kind=row.kind,
            description=row.description,
            unit=row.unit,
            volume=row.volume,
            material=row.unit_price_material,
            services=row.unit_price_services,
        )
        for row in rows
    ]


def _fingerprint(inputs: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _time(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _document_record(source: Source) -> dict[str, Any]:
    document = source.document
    return {
        "document_id": str(document.id),
        "vendor_id": str(document.vendor_id) if document.vendor_id else None,
        "original_filename": document.original_filename,
        "sha256": document.sha256,
        "uploaded_at": _time(document.uploaded_at),
        "revision": source.review.revision,
        "confirmed_at": _time(source.review.confirmed_at),
    }


def _latest(
    db: Session, procurement_id: uuid.UUID, vendor_id: uuid.UUID
) -> PriceDeviationEvaluationRow | None:
    return db.scalar(
        select(PriceDeviationEvaluationRow)
        .where(
            PriceDeviationEvaluationRow.procurement_id == procurement_id,
            PriceDeviationEvaluationRow.vendor_id == vendor_id,
        )
        .order_by(
            PriceDeviationEvaluationRow.created_at.desc(),
            PriceDeviationEvaluationRow.id.desc(),
        )
        .limit(1)
    )


def _evaluate(
    db: Session,
    account: Account,
    procurement: ProcurementRow,
    vendor: VendorRow,
    oe: Source,
    offer: Source,
    oe_lines: list[Line],
) -> PriceDeviationEvaluationRow | None:
    decisive = {
        "oe": {"document_id": str(oe.document.id), "revision": oe.review.revision},
        "offer": {
            "document_id": str(offer.document.id),
            "revision": offer.review.revision,
        },
        "vendor": {"vendor_id": str(vendor.id), "name": vendor.name},
        "policy": POLICY,
        "pairing": PAIRING_RULE,
    }
    fingerprint = _fingerprint(decisive)
    latest = _latest(db, procurement.id, vendor.id)
    if latest is not None and latest.inputs_fingerprint == fingerprint:
        return None
    outcome = calculate(
        oe_lines,
        _lines(db, offer),
        oe_name=oe.document.original_filename,
        offer_name=offer.document.original_filename,
    )
    evaluation_id = uuid.uuid4()
    snapshot = {
        "procurement": {
            "id": str(procurement.id),
            "name": procurement.name,
            "number": procurement.number,
        },
        "vendor": {"vendor_id": str(vendor.id), "name": vendor.name},
        "oe": _document_record(oe),
        "offer": _document_record(offer),
        "policy": POLICY,
        "pairing": PAIRING_RULE,
        "status": outcome.status,
        "pairs": outcome.pairs,
        "rows": outcome.rows,
        "summary": outcome.summary,
        "unevaluated": [item.record() for item in outcome.unevaluated],
    }
    row = PriceDeviationEvaluationRow(
        id=evaluation_id,
        procurement_id=procurement.id,
        vendor_id=vendor.id,
        vendor_name=vendor.name,
        oe_document_id=oe.document.id,
        oe_revision=oe.review.revision,
        offer_document_id=offer.document.id,
        offer_revision=offer.review.revision,
        status=outcome.status,
        classified=outcome.classified,
        timpang=outcome.timpang,
        unevaluated=len(outcome.unevaluated),
        inputs_fingerprint=fingerprint,
        snapshot=snapshot,
        created_by_account_id=account.id,
        created_by_name=account.name,
    )
    db.add(row)
    db.flush()
    activity.record(
        db,
        account,
        module="PRICE_DEVIATION",
        type="EVALUATED",
        summary="Evaluasi Harga Timpang selesai",
        procurement_id=procurement.id,
        snapshot_id=evaluation_id,
        details={
            "vendor_id": str(vendor.id),
            "status": outcome.status,
            "classified": outcome.classified,
            "timpang": outcome.timpang,
            "unevaluated": len(outcome.unevaluated),
        },
    )
    db.refresh(row)
    return row


def recalculate(
    db: Session, account: Account, procurement_id: uuid.UUID
) -> list[PriceDeviationEvaluationRow]:
    """Brings every Vendor's Harga Timpang up to date; the new results."""
    procurement = _procurement(db, procurement_id, lock=True)
    oes = _confirmed(db, procurement_id, "OE")
    if len(oes) != 1:  # none confirmed (one current OE per Pengadaan)
        return []
    oe = oes[0]
    offers = _confirmed(db, procurement_id, "VENDOR_BID")
    if not offers:
        return []
    vendors = {
        vendor.id: vendor
        for vendor in db.scalars(
            select(VendorRow).where(VendorRow.procurement_id == procurement_id)
        )
    }
    oe_lines = _lines(db, oe)
    created = []
    for offer in offers:
        vendor = vendors.get(offer.document.vendor_id)  # pyright: ignore[reportArgumentType]
        if vendor is None:
            continue
        row = _evaluate(db, account, procurement, vendor, oe, offer, oe_lines)
        if row is not None:
            created.append(row)
    return created


def list_evaluations(
    db: Session, procurement_id: uuid.UUID | None = None
) -> list[PriceDeviationEvaluationRow]:
    """Newest first."""
    query = select(PriceDeviationEvaluationRow).order_by(
        PriceDeviationEvaluationRow.created_at.desc(),
        PriceDeviationEvaluationRow.id.desc(),
    )
    if procurement_id is not None:
        _procurement(db, procurement_id)
        query = query.where(
            PriceDeviationEvaluationRow.procurement_id == procurement_id
        )
    return list(db.scalars(query))


def get_evaluation(
    db: Session, procurement_id: uuid.UUID, evaluation_id: uuid.UUID
) -> PriceDeviationEvaluationRow:
    _procurement(db, procurement_id)
    row = db.get(PriceDeviationEvaluationRow, evaluation_id)
    if row is None or row.procurement_id != procurement_id:
        raise PriceResultError("EVALUATION_NOT_FOUND", 404)
    return row


def record_export(
    db: Session, account: Account, procurement_id: uuid.UUID, evaluation_id: uuid.UUID
) -> None:
    """The report is made in the browser from the saved result; this notes it."""
    get_evaluation(db, procurement_id, evaluation_id)
    activity.record(
        db,
        account,
        module="PRICE_DEVIATION",
        type="EXPORTED",
        summary="Laporan Excel dibuat",
        procurement_id=procurement_id,
        snapshot_id=evaluation_id,
    )
