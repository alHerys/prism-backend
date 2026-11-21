"""Reviewing, confirming and removing a Form A5 of a Pengadaan.

Every command names the revision it was based on and is refused with
`STALE_REVISION` when another Akun changed the review since. A correction that
changes a figure raises the revision and undoes a confirmation; confirming
needs every warning verified and every figure present. Removing only marks the
document; its file, candidate and review stay for earlier Hasil Evaluasi.
Each command records its Aktivitas in the same transaction, with the actor
from the session.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.revisions import require_revision
from app.modules.accounts.application.models import Account
from app.modules.activity.application import service as activity
from app.modules.procurement.application import service as procurement

from ..contracts import DocumentError
from ..domain import form_a5_review as rules
from ..domain.form_a5_review import (
    CostLine,
    CostTable,
    CostTotal,
    FormA5Values,
    ReviewRuleError,
)
from ..infrastructure.tables import (
    DocumentRow,
    ExtractionCandidateRow,
    FormA5CostLineRow,
    FormA5CostTotalRow,
    FormA5ReviewRow,
)


@dataclass(frozen=True)
class Warning:
    id: str
    message: str


@dataclass(frozen=True)
class Actor:
    account_id: uuid.UUID
    name: str


@dataclass(frozen=True)
class Review:
    revision: int
    status: str
    values: FormA5Values
    warnings: tuple[Warning, ...]
    verified_issue_ids: tuple[str, ...]
    # Figures that differ from the candidate the review started from.
    corrected_fields: tuple[str, ...]
    updated_at: datetime | None
    updated_by: Actor | None
    confirmed_at: datetime | None
    confirmed_by: Actor | None


def _actor_record(actor: Actor | None) -> dict | None:
    if actor is None:
        return None
    return {"account_id": str(actor.account_id), "name": actor.name}


def _amounts(total: CostLine | CostTotal) -> dict:
    return {
        "domestic": rules.text(total.domestic),
        "foreign": rules.text(total.foreign),
        "total": rules.text(total.total),
    }


def review_record(review: Review) -> dict:
    """The review as JSON: what the API sends and what a Hasil Evaluasi freezes.
    Figures are decimal text (TKDN a ratio), null while unread."""
    values = review.values
    table = values.table
    return {
        "revision": review.revision,
        "status": review.status,
        "values": {
            f: None if (v := getattr(values, f)) is None else rules.text(v)
            for f in rules.A5_FIGURES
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
                "offer_total": rules.text(table.printed_offer_total),
            },
        },
        "warnings": [{"id": w.id, "message": w.message} for w in review.warnings],
        "verified_issue_ids": list(review.verified_issue_ids),
        "corrected_fields": list(review.corrected_fields),
        "updated_at": review.updated_at.isoformat() if review.updated_at else None,
        "updated_by": _actor_record(review.updated_by),
        "confirmed_at": review.confirmed_at.isoformat()
        if review.confirmed_at
        else None,
        "confirmed_by": _actor_record(review.confirmed_by),
    }


def _warnings(messages: list[str]) -> list[dict[str, str]]:
    """Issue ids are positions within one revision: a correction raises the
    revision, so an id never names a warning the Evaluator did not see."""
    return [{"id": f"w{i + 1}", "message": m} for i, m in enumerate(messages)]


def _latest_candidate(db: Session, document_id: uuid.UUID) -> ExtractionCandidateRow:
    row = db.scalar(
        select(ExtractionCandidateRow)
        .where(ExtractionCandidateRow.document_id == document_id)
        .order_by(
            ExtractionCandidateRow.created_at.desc(), ExtractionCandidateRow.id.desc()
        )
        .limit(1)
    )
    if row is None:  # every upload stores one, even when reading failed
        raise DocumentError("RESOURCE_NOT_FOUND", 404)
    return row


def _starting_point(
    candidate: ExtractionCandidateRow,
) -> tuple[FormA5Values, list[str]]:
    values, table_warnings = rules.candidate_values(candidate.candidate)
    values = rules.reconciled(values)
    extracted = [*candidate.warnings, *table_warnings]
    return values, extracted


def _store_table(db: Session, document_id: uuid.UUID, table: CostTable | None) -> None:
    db.execute(
        delete(FormA5CostLineRow).where(FormA5CostLineRow.document_id == document_id)
    )
    db.execute(
        delete(FormA5CostTotalRow).where(FormA5CostTotalRow.document_id == document_id)
    )
    if table is None:
        return
    for section, lines in (("GOODS", table.goods), ("SERVICES", table.services)):
        for position, line in enumerate(lines):
            db.add(
                FormA5CostLineRow(
                    document_id=document_id,
                    section=section,
                    position=position,
                    name=line.name,
                    domestic=line.domestic,
                    foreign_cost=line.foreign,
                    printed_total=line.total,
                )
            )
    for level, total in (
        ("GOODS", table.printed_goods),
        ("SERVICES", table.printed_services),
        ("COMBINED", table.printed_combined),
    ):
        db.add(
            FormA5CostTotalRow(
                document_id=document_id,
                level=level,
                domestic=total.domestic,
                foreign_cost=total.foreign,
                total=total.total,
            )
        )
    db.flush()


def _set_values(row: FormA5ReviewRow, values: FormA5Values) -> None:
    for field in rules.A5_FIGURES:
        setattr(row, field, getattr(values, field))
    row.printed_offer_total = (
        values.table.printed_offer_total if values.table is not None else None
    )


def create_review(
    db: Session,
    account: Account,
    document_id: uuid.UUID,
    candidate: ExtractionCandidateRow | None = None,
) -> FormA5ReviewRow:
    """The review a Form A5 starts with: revision 1, the candidate's figures."""
    candidate = candidate or _latest_candidate(db, document_id)
    values, extracted = _starting_point(candidate)
    row = FormA5ReviewRow(
        document_id=document_id,
        candidate_id=candidate.id,
        revision=1,
        status="REVIEW_REQUIRED",
        warnings=_warnings(rules.review_warnings(extracted, values)),
        verified_issue_ids=[],
        updated_by_account_id=account.id,
        updated_by_name=account.name,
    )
    _set_values(row, values)
    db.add(row)
    db.flush()
    _store_table(db, document_id, values.table)
    return row


def _table_of(
    db: Session, document_id: uuid.UUID, offer_total: Decimal | None
) -> CostTable | None:
    if offer_total is None:
        return None
    lines = list(
        db.scalars(
            select(FormA5CostLineRow)
            .where(FormA5CostLineRow.document_id == document_id)
            .order_by(FormA5CostLineRow.section, FormA5CostLineRow.position)
        )
    )
    totals = {
        t.level: CostTotal(t.domestic, t.foreign_cost, t.total)
        for t in db.scalars(
            select(FormA5CostTotalRow).where(
                FormA5CostTotalRow.document_id == document_id
            )
        )
    }

    def section(name: str) -> tuple[CostLine, ...]:
        return tuple(
            CostLine(x.name, x.domestic, x.foreign_cost, x.printed_total)
            for x in lines
            if x.section == name
        )

    return CostTable(
        goods=section("GOODS"),
        services=section("SERVICES"),
        printed_goods=totals["GOODS"],
        printed_services=totals["SERVICES"],
        printed_combined=totals["COMBINED"],
        printed_offer_total=offer_total,
    )


def _values_of(db: Session, row: FormA5ReviewRow) -> FormA5Values:
    return FormA5Values(
        **{f: getattr(row, f) for f in rules.A5_FIGURES},
        table=_table_of(db, row.document_id, row.printed_offer_total),
    )


def _corrected(values: FormA5Values, start: FormA5Values) -> tuple[str, ...]:
    fields = [f for f in rules.A5_FIGURES if getattr(values, f) != getattr(start, f)]
    if values.table != start.table:
        fields.append("komponen_biaya")
    return tuple(fields)


def _review(db: Session, row: FormA5ReviewRow) -> Review:
    values = _values_of(db, row)
    start, _ = _starting_point(db.get_one(ExtractionCandidateRow, row.candidate_id))
    return Review(
        revision=row.revision,
        status=row.status,
        values=values,
        warnings=tuple(Warning(w["id"], w["message"]) for w in row.warnings),
        verified_issue_ids=tuple(row.verified_issue_ids),
        corrected_fields=_corrected(values, start),
        updated_at=row.updated_at,
        updated_by=Actor(row.updated_by_account_id, row.updated_by_name),
        confirmed_at=row.confirmed_at,
        confirmed_by=Actor(row.confirmed_by_account_id, row.confirmed_by_name)
        if row.confirmed_by_account_id is not None and row.confirmed_by_name
        else None,
    )


def _initial(db: Session, document_id: uuid.UUID) -> Review:
    """A Form A5 kept before reviews were stored: its review as it starts."""
    candidate = _latest_candidate(db, document_id)
    values, extracted = _starting_point(candidate)
    return Review(
        revision=1,
        status="REVIEW_REQUIRED",
        values=values,
        warnings=tuple(
            Warning(w["id"], w["message"])
            for w in _warnings(rules.review_warnings(extracted, values))
        ),
        verified_issue_ids=(),
        corrected_fields=(),
        updated_at=None,
        updated_by=None,
        confirmed_at=None,
        confirmed_by=None,
    )


def reviews_of(db: Session, document_ids: list[uuid.UUID]) -> dict[uuid.UUID, Review]:
    if not document_ids:
        return {}
    rows = {
        r.document_id: r
        for r in db.scalars(
            select(FormA5ReviewRow).where(FormA5ReviewRow.document_id.in_(document_ids))
        )
    }
    return {
        d: _review(db, rows[d]) if d in rows else _initial(db, d) for d in document_ids
    }


# --- commands ----------------------------------------------------------------


def _locked_document(
    db: Session, procurement_id: uuid.UUID, document_id: uuid.UUID
) -> DocumentRow:
    # The Pengadaan first: a command may go on to recalculate HEA, which locks
    # the Pengadaan and then its documents.
    procurement.require_procurement(db, procurement_id, lock=True)
    row = db.get(DocumentRow, document_id, with_for_update=True)
    if row is None or row.procurement_id != procurement_id or row.role != "FORM_A5":
        raise DocumentError("RESOURCE_NOT_FOUND", 404)
    return row


def _current(document: DocumentRow) -> None:
    if document.removed_at is not None:
        raise DocumentError("DOCUMENT_REMOVED", 409)
    if document.superseded_by_id is not None:
        raise DocumentError("DOCUMENT_REPLACED", 409)


def _review_row(
    db: Session, account: Account, document_id: uuid.UUID
) -> FormA5ReviewRow:
    """Locked with its document; created as it starts for an older Form A5."""
    row = db.get(FormA5ReviewRow, document_id, with_for_update=True)
    return row or create_review(db, account, document_id)


def get_review(
    db: Session, procurement_id: uuid.UUID, document_id: uuid.UUID
) -> Review:
    procurement.require_procurement(db, procurement_id)
    document = db.get(DocumentRow, document_id)
    if (
        document is None
        or document.procurement_id != procurement_id
        or document.role != "FORM_A5"
    ):
        raise DocumentError("RESOURCE_NOT_FOUND", 404)
    return reviews_of(db, [document_id])[document_id]


@dataclass(frozen=True)
class Correction:
    expected_revision: int
    values: dict[str, Any]
    komponen_biaya: dict[str, Any] | None


def _corrected_values(correction: Correction) -> FormA5Values:
    figures = {
        f: rules.parse_amount(correction.values.get(f), ratio=f.startswith("tkdn"))
        for f in rules.A5_FIGURES
    }
    table = (
        rules.read_table(correction.komponen_biaya)
        if correction.komponen_biaya is not None
        else None
    )
    return FormA5Values(**figures, table=table)


def save_review(
    db: Session,
    account: Account,
    procurement_id: uuid.UUID,
    document_id: uuid.UUID,
    correction: Correction,
) -> None:
    document = _locked_document(db, procurement_id, document_id)
    _current(document)
    row = _review_row(db, account, document_id)
    require_revision(row.revision, correction.expected_revision)
    try:
        values = _corrected_values(correction)
        candidate = db.get_one(ExtractionCandidateRow, row.candidate_id)
        start, extracted = _starting_point(candidate)
        rules.ensure_printed_table(start, values)
    except ReviewRuleError as exc:
        raise DocumentError(exc.code) from exc
    values = rules.reconciled(values)
    if rules.same_values(values, _values_of(db, row)):
        return
    previous = _values_of(db, row)
    changed = [
        f for f in rules.A5_FIGURES if getattr(values, f) != getattr(previous, f)
    ]
    if values.table != previous.table:
        changed.append("komponen_biaya")
    _set_values(row, values)
    _store_table(db, document_id, values.table)
    row.revision += 1
    row.status = "REVIEW_REQUIRED"
    row.warnings = _warnings(rules.review_warnings(extracted, values))
    row.verified_issue_ids = []
    row.confirmed_at = None
    row.confirmed_by_account_id = None
    row.confirmed_by_name = None
    row.updated_at = datetime.now(UTC)
    row.updated_by_account_id = account.id
    row.updated_by_name = account.name
    db.flush()
    activity.record(
        db,
        account,
        module="HEA",
        type="CORRECTED",
        summary=f"Nilai {document.original_filename} diperbarui",
        procurement_id=procurement_id,
        details={
            "document_id": str(document_id),
            "revision": row.revision,
            "fields": changed,
        },
    )


def confirm_review(
    db: Session,
    account: Account,
    procurement_id: uuid.UUID,
    document_id: uuid.UUID,
    expected_revision: int,
    verified_issue_ids: list[str],
) -> bool:
    """`True` when the review was confirmed now, `False` when it already was."""
    document = _locked_document(db, procurement_id, document_id)
    _current(document)
    row = _review_row(db, account, document_id)
    require_revision(row.revision, expected_revision)
    if any(getattr(row, f) is None for f in rules.A5_FIGURES):
        raise DocumentError("REVIEW_VALUES_REQUIRED")
    if row.status == "CONFIRMED":
        return False
    known = [w["id"] for w in row.warnings]
    supplied = set(verified_issue_ids)
    if len(supplied) != len(verified_issue_ids) or supplied - set(known):
        raise DocumentError("REVIEW_ACKNOWLEDGEMENT_INVALID")
    if set(known) - supplied:
        raise DocumentError("REVIEW_VERIFICATION_REQUIRED")
    now = datetime.now(UTC)
    row.status = "CONFIRMED"
    # In warning order, whatever order the page sent.
    row.verified_issue_ids = known
    row.confirmed_at = now
    row.confirmed_by_account_id = account.id
    row.confirmed_by_name = account.name
    db.flush()
    activity.record(
        db,
        account,
        module="HEA",
        type="CONFIRMED",
        summary=f"{document.original_filename} dikonfirmasi",
        procurement_id=procurement_id,
        details={"document_id": str(document_id), "revision": row.revision},
    )
    return True


def remove_document(
    db: Session,
    account: Account,
    procurement_id: uuid.UUID,
    document_id: uuid.UUID,
    expected_revision: int,
) -> None:
    """Marks the document removed. Its file, candidate and review are kept."""
    document = _locked_document(db, procurement_id, document_id)
    _current(document)
    row = db.get(FormA5ReviewRow, document_id, with_for_update=True)
    require_revision(row.revision if row is not None else 1, expected_revision)
    document.removed_at = datetime.now(UTC)
    document.removed_by_account_id = account.id
    document.removed_by_name = account.name
    db.flush()
    activity.record(
        db,
        account,
        module="HEA",
        type="REMOVED",
        summary=f"{document.original_filename} dihapus dari vendor",
        procurement_id=procurement_id,
        details={"document_id": str(document_id), "vendor_id": str(document.vendor_id)},
    )
