"""Preferensi and Hasil Evaluasi HEA of a Pengadaan, kept in PostgreSQL.

The behaviour is the frontend's (`infrastructure/local/evaluations/hea.ts`):

- Saving other Preferensi raises the revision and undoes the confirmation;
  the same values change nothing. There are no default values.
- Calculating needs confirmed Preferensi and names the Form A5 to use, each
  with the review revision it was read at. Only a current (not replaced, not
  removed) Form A5 whose review is confirmed is used, one per Vendor.
- Vendors without a selected Form A5 are left out and the result is a
  Peringkat Parsial; so are Vendors the domain finds invalid.
- The same inputs as the latest result give that result back; nothing new is
  recorded.

The figures come from the reviews in PostgreSQL and go through the baseline
domain function `evaluate_vendors`. The result is frozen: its rows and a JSONB
copy of the inputs never change afterwards. "Dihitung oleh" is the signed in
Akun; the domain never sees it.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.revisions import require_revision
from app.modules.accounts.application.models import Account
from app.modules.activity.application import service as activity
from app.modules.documents.application import review as reviews
from app.modules.documents.domain.form_a5_review import (
    ReviewRuleError,
    parse_amount,
    text,
)
from app.modules.documents.infrastructure.tables import DocumentRow, FormA5ReviewRow
from app.modules.procurement.infrastructure.tables import ProcurementRow, VendorRow

from ..domain import (
    SAMPLE_POLICY,
    EvaluationStatus,
    ProcurementPreferences,
    ReviewStatus,
    ValidatedFormA5,
    evaluate_vendors,
)
from ..domain.report_figures import report_figures
from ..infrastructure.tables import (
    HEAEvaluationRow,
    HEAEvaluationVendorRow,
    HEAPreferenceRow,
)

POLICY = SAMPLE_POLICY


class HEAError(Exception):
    """A refused HEA command; `field` names the input it is about, if any."""

    def __init__(self, code: str, status: int = 422, field: str | None = None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.field = field


@dataclass(frozen=True)
class Actor:
    account_id: uuid.UUID
    name: str


@dataclass(frozen=True)
class Preferences:
    procurement_id: uuid.UUID
    revision: int
    preferensi_barang: Decimal | None
    preferensi_jasa: Decimal | None
    confirmed: bool
    updated_at: datetime | None
    updated_by: Actor | None
    confirmed_at: datetime | None
    confirmed_by: Actor | None


@dataclass(frozen=True)
class Evaluation:
    id: uuid.UUID
    procurement_id: uuid.UUID
    status: str
    created_at: datetime
    created_by: Actor
    rows: tuple[HEAEvaluationVendorRow, ...]
    snapshot: dict[str, Any]


@dataclass(frozen=True)
class SelectedDocument:
    document_id: uuid.UUID
    expected_revision: int


# --- Preferensi --------------------------------------------------------------


def _procurement(db: Session, procurement_id: uuid.UUID, *, lock: bool = False):
    row = db.get(ProcurementRow, procurement_id, with_for_update=lock)
    if row is None:
        raise HEAError("PROCUREMENT_NOT_FOUND", 404)
    return row


def _preferences(
    procurement_id: uuid.UUID, row: HEAPreferenceRow | None
) -> Preferences:
    if row is None:
        return Preferences(procurement_id, 0, None, None, False, None, None, None, None)
    return Preferences(
        procurement_id=row.procurement_id,
        revision=row.revision,
        preferensi_barang=row.preferensi_barang,
        preferensi_jasa=row.preferensi_jasa,
        confirmed=row.confirmed,
        updated_at=row.updated_at,
        updated_by=Actor(row.updated_by_account_id, row.updated_by_name),
        confirmed_at=row.confirmed_at,
        confirmed_by=Actor(row.confirmed_by_account_id, row.confirmed_by_name)
        if row.confirmed_by_account_id is not None and row.confirmed_by_name
        else None,
    )


def get_preferences(db: Session, procurement_id: uuid.UUID) -> Preferences:
    _procurement(db, procurement_id)
    return _preferences(procurement_id, db.get(HEAPreferenceRow, procurement_id))


def list_preferences(db: Session) -> list[Preferences]:
    """Every Pengadaan that has Preferensi; the others are at revision 0."""
    rows = db.scalars(
        select(HEAPreferenceRow).order_by(HEAPreferenceRow.procurement_id)
    )
    return [_preferences(row.procurement_id, row) for row in rows]


def _ratio(raw: object, field: str) -> Decimal:
    try:
        return parse_amount(raw, ratio=True)
    except ReviewRuleError as exc:
        raise HEAError("INVALID_VALUE", 422, field) from exc


def save_preferences(
    db: Session,
    account: Account,
    procurement_id: uuid.UUID,
    *,
    expected_revision: int,
    preferensi_barang: str,
    preferensi_jasa: str,
) -> Preferences:
    _procurement(db, procurement_id, lock=True)
    row = db.get(HEAPreferenceRow, procurement_id, with_for_update=True)
    require_revision(row.revision if row else 0, expected_revision)
    goods = _ratio(preferensi_barang, "preferensi_barang")
    services = _ratio(preferensi_jasa, "preferensi_jasa")
    if row is not None and (row.preferensi_barang, row.preferensi_jasa) == (
        goods,
        services,
    ):
        return _preferences(procurement_id, row)
    if row is None:
        row = HEAPreferenceRow(procurement_id=procurement_id, revision=0)
        db.add(row)
    row.revision += 1
    row.preferensi_barang = goods
    row.preferensi_jasa = services
    row.confirmed = False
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
        summary="Preferensi pengadaan diperbarui",
        procurement_id=procurement_id,
        details={"preference_revision": row.revision},
    )
    return _preferences(procurement_id, row)


def confirm_preferences(
    db: Session,
    account: Account,
    procurement_id: uuid.UUID,
    *,
    expected_revision: int,
) -> Preferences:
    _procurement(db, procurement_id, lock=True)
    row = db.get(HEAPreferenceRow, procurement_id, with_for_update=True)
    require_revision(row.revision if row else 0, expected_revision)
    if row is None:
        raise HEAError("PREFERENCES_REQUIRED")
    if row.confirmed:
        return _preferences(procurement_id, row)
    row.confirmed = True
    row.confirmed_at = datetime.now(UTC)
    row.confirmed_by_account_id = account.id
    row.confirmed_by_name = account.name
    db.flush()
    activity.record(
        db,
        account,
        module="HEA",
        type="CONFIRMED",
        summary="Preferensi pengadaan dikonfirmasi",
        procurement_id=procurement_id,
        details={"preference_revision": row.revision},
    )
    recalculate(db, account, procurement_id)
    return _preferences(procurement_id, row)


# --- Hasil Evaluasi ----------------------------------------------------------


def _actor_record(actor: Actor | None) -> dict | None:
    if actor is None:
        return None
    return {"account_id": str(actor.account_id), "name": actor.name}


def _time(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _optional(value: Decimal | None) -> str | None:
    return None if value is None else text(value)


def _selected_documents(
    db: Session, procurement_id: uuid.UUID, selection: list[SelectedDocument]
) -> list[tuple[DocumentRow, FormA5ReviewRow]]:
    """Locked, checked and in the order the pages list them (newest first)."""
    if not selection:
        raise HEAError("DOCUMENTS_REQUIRED", 422, "documents")
    expected: dict[uuid.UUID, int] = {}
    for item in selection:
        # The same document twice is one choice, as in the frontend.
        if expected.setdefault(item.document_id, item.expected_revision) != (
            item.expected_revision
        ):
            raise HEAError("INVALID_SELECTION", 422, "documents")
    chosen = []
    for document_id in sorted(expected):  # one lock order for every command
        document = db.get(DocumentRow, document_id, with_for_update=True)
        if document is None or document.procurement_id != procurement_id:
            raise HEAError("DOCUMENT_NOT_FOUND", 404, "documents")
        if document.role != "FORM_A5":
            raise HEAError("WRONG_SCOPE", 422, "documents")
        if document.removed_at is not None:
            raise HEAError("DOCUMENT_REMOVED", 409, "documents")
        if document.superseded_by_id is not None:
            raise HEAError("DOCUMENT_REPLACED", 409, "documents")
        review = db.get(FormA5ReviewRow, document_id, with_for_update=True)
        require_revision(review.revision if review else 1, expected[document_id])
        if review is None or review.status != "CONFIRMED":
            raise HEAError("CONFIRMATION_REQUIRED", 422, "documents")
        chosen.append((document, review))
    vendors = [document.vendor_id for document, _ in chosen]
    if len(set(vendors)) != len(vendors):
        raise HEAError("DUPLICATE_VENDOR", 422, "documents")
    chosen.sort(key=lambda pair: (pair[0].uploaded_at, pair[0].id), reverse=True)
    return chosen


def _fingerprint(inputs: dict[str, Any]) -> str:
    """Of what decides the result, not of who did what when."""
    return hashlib.sha256(
        json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _latest_row(db: Session, procurement_id: uuid.UUID) -> HEAEvaluationRow | None:
    return db.scalar(
        select(HEAEvaluationRow)
        .where(HEAEvaluationRow.procurement_id == procurement_id)
        .order_by(HEAEvaluationRow.created_at.desc(), HEAEvaluationRow.id.desc())
        .limit(1)
    )


def evaluate(
    db: Session,
    account: Account,
    procurement_id: uuid.UUID,
    *,
    expected_preferences_revision: int,
    documents: list[SelectedDocument],
) -> tuple[Evaluation, bool]:
    """Calculates and saves a Hasil Evaluasi; `True` when a new one was saved."""
    procurement = _procurement(db, procurement_id, lock=True)
    preference_row = db.get(HEAPreferenceRow, procurement_id, with_for_update=True)
    require_revision(
        preference_row.revision if preference_row else 0, expected_preferences_revision
    )
    if preference_row is None or not preference_row.confirmed:
        raise HEAError("PREFERENCES_REQUIRED")
    chosen = _selected_documents(db, procurement_id, documents)
    vendors = list(
        db.scalars(
            select(VendorRow)
            .where(VendorRow.procurement_id == procurement_id)
            .order_by(VendorRow.created_at, VendorRow.id)
        )
    )
    names = {vendor.id: vendor.name for vendor in vendors}
    frozen = reviews.reviews_of(db, [document.id for document, _ in chosen])
    preferences = _preferences(procurement_id, preference_row)

    # What decides the result: the dedup key and the start of the frozen copy.
    decisive = {
        "preferences": {
            "revision": preferences.revision,
            "preferensi_barang": text(preference_row.preferensi_barang),
            "preferensi_jasa": text(preference_row.preferensi_jasa),
        },
        "policy": {
            "policy_id": POLICY.policy_id,
            "status": POLICY.status,
            "min_tkdn_barang": text(POLICY.min_tkdn_barang),
            "min_tkdn_jasa": text(POLICY.min_tkdn_jasa),
            "precision": POLICY.precision,
            "rounding": "ROUND_HALF_UP",
            "display_rounding": POLICY.display_rounding,
        },
        "documents": [
            {
                "document_id": str(document.id),
                "vendor_id": str(document.vendor_id),
                "revision": review.revision,
                "values": reviews.review_record(frozen[document.id])["values"],
                "komponen_biaya": reviews.review_record(frozen[document.id])[
                    "komponen_biaya"
                ],
            }
            for document, review in chosen
        ],
        "vendors": [{"vendor_id": str(v.id), "name": v.name} for v in vendors],
    }
    fingerprint = _fingerprint(decisive)
    latest = _latest_row(db, procurement_id)
    if latest is not None and latest.inputs_fingerprint == fingerprint:
        return _evaluation(db, latest), False

    evaluation_id = uuid.uuid4()
    forms = [
        ValidatedFormA5(
            procurement_id=str(procurement_id),
            vendor_id=str(document.vendor_id),
            vendor_name=names[document.vendor_id],  # pyright: ignore[reportArgumentType]
            source_document_id=str(document.id),
            hpb=review.hpb,
            hpj=review.hpj,
            tkdn_barang=review.tkdn_barang,
            tkdn_jasa=review.tkdn_jasa,
            knb=review.knb,
            review_status=ReviewStatus(review.status),
        )
        for document, review in chosen
    ]
    result = evaluate_vendors(
        str(evaluation_id),
        str(procurement_id),
        forms,
        ProcurementPreferences(
            procurement_id=str(procurement_id),
            preferensi_barang=preference_row.preferensi_barang,
            preferensi_jasa=preference_row.preferensi_jasa,
            confirmation_status=ReviewStatus.CONFIRMED,
        ),
        POLICY,
    )
    if result.status == EvaluationStatus.NO_VALID_VENDORS:
        raise HEAError("NO_VALID_VENDORS")

    by_document = {document.id: (document, review) for document, review in chosen}
    selected_vendors = {document.vendor_id for document, _ in chosen}
    excluded = [
        {
            "vendor_id": str(v.id),
            "vendor_name": v.name,
            "reason": "NOT_SELECTED",
            "issues": [],
        }
        for v in vendors
        if v.id not in selected_vendors
    ] + [
        {
            "vendor_id": item.vendor_id,
            "vendor_name": names[uuid.UUID(item.vendor_id)],
            "reason": "INVALID",
            "issues": [{"code": i.code, "field": i.field} for i in item.issues],
        }
        for item in result.excluded_vendors
    ]
    status = "PARTIAL" if excluded else "COMPLETE"
    rows = []
    for position, ranked in enumerate(result.leaderboard):
        calc = ranked.calculation
        form = calc.form
        document, review = by_document[uuid.UUID(form.source_document_id)]
        assert form.hpb is not None and form.hpj is not None  # validated
        assert form.tkdn_barang is not None and form.tkdn_jasa is not None
        assert form.knb is not None
        figures = report_figures(
            form.hpb, form.hpj, form.tkdn_barang, form.tkdn_jasa, POLICY
        )
        rows.append(
            HEAEvaluationVendorRow(
                evaluation_id=evaluation_id,
                position=position,
                vendor_id=document.vendor_id,
                vendor_name=form.vendor_name,
                document_id=document.id,
                document_revision=review.revision,
                rank=ranked.rank,
                tied=ranked.tied,
                hpb=form.hpb,
                hpj=form.hpj,
                knb=form.knb,
                tkdn_barang=form.tkdn_barang,
                tkdn_jasa=form.tkdn_jasa,
                total=figures.total,
                tkdn_gabungan=figures.tkdn_gabungan,
                kp_barang=calc.kp_barang,
                kp_jasa=calc.kp_jasa,
                he_barang=calc.he_barang,
                he_jasa=calc.he_jasa,
                he_gabungan=calc.he_gabungan,
                hea=calc.hea,
                hea_display=calc.hea_display,
            )
        )
    snapshot = {
        "procurement": {
            "id": str(procurement.id),
            "name": procurement.name,
            "number": procurement.number,
            "function_name": procurement.function_name,
            "category": procurement.category,
        },
        **decisive,
        "preferences": {
            **decisive["preferences"],
            "confirmed_at": _time(preferences.confirmed_at),
            "confirmed_by": _actor_record(preferences.confirmed_by),
        },
        "documents": [
            {
                "document_id": str(document.id),
                "vendor_id": str(document.vendor_id),
                "vendor_name": names[document.vendor_id],  # pyright: ignore[reportArgumentType]
                "original_filename": document.original_filename,
                "sha256": document.sha256,
                "uploaded_at": _time(document.uploaded_at),
                "candidate_id": str(review.candidate_id),
                "review": reviews.review_record(frozen[document.id]),
            }
            for document, review in chosen
        ],
        "status": status,
        "results": [_result_record(row) for row in rows],
        "excluded": excluded,
    }
    row = HEAEvaluationRow(
        id=evaluation_id,
        procurement_id=procurement_id,
        status=status,
        policy_id=POLICY.policy_id,
        preference_revision=preferences.revision,
        preferensi_barang=preference_row.preferensi_barang,
        preferensi_jasa=preference_row.preferensi_jasa,
        inputs_fingerprint=fingerprint,
        snapshot=snapshot,
        created_by_account_id=account.id,
        created_by_name=account.name,
    )
    db.add(row)
    db.flush()
    db.add_all(rows)
    db.flush()
    activity.record(
        db,
        account,
        module="HEA",
        type="EVALUATED",
        summary="Evaluasi HEA selesai",
        procurement_id=procurement_id,
        snapshot_id=evaluation_id,
        details={"status": status, "preference_revision": preferences.revision},
    )
    db.refresh(row)
    return _evaluation(db, row), True


def recalculate(
    db: Session, account: Account, procurement_id: uuid.UUID
) -> Evaluation | None:
    """Brings HEA up to date after a command that may change its inputs.

    The frontend's `refreshHEA`: with confirmed Preferensi, calculates from
    every confirmed current Form A5 of the Pengadaan, at the revisions saved
    now. Callers run it in the transaction of the command, so the command and
    its result are saved together or not at all. Nothing is calculated without
    confirmed Preferensi or a confirmed Form A5, and the same inputs as the
    latest result record nothing new.
    """
    _procurement(db, procurement_id, lock=True)
    preference_row = db.get(HEAPreferenceRow, procurement_id, with_for_update=True)
    if preference_row is None or not preference_row.confirmed:
        return None
    eligible = db.execute(
        select(DocumentRow.id, FormA5ReviewRow.revision)
        .join(FormA5ReviewRow, FormA5ReviewRow.document_id == DocumentRow.id)
        .join(VendorRow, VendorRow.id == DocumentRow.vendor_id)
        .where(
            DocumentRow.procurement_id == procurement_id,
            VendorRow.procurement_id == procurement_id,
            DocumentRow.role == "FORM_A5",
            DocumentRow.removed_at.is_(None),
            DocumentRow.superseded_by_id.is_(None),
            FormA5ReviewRow.status == "CONFIRMED",
        )
    ).all()
    if not eligible:
        return None
    try:
        evaluation, _ = evaluate(
            db,
            account,
            procurement_id,
            expected_preferences_revision=preference_row.revision,
            documents=[SelectedDocument(*document) for document in eligible],
        )
    except HEAError as exc:
        # The domain left every Vendor out; there is no ranking to record.
        if exc.code == "NO_VALID_VENDORS":
            return None
        raise
    return evaluation


def _result_record(row: HEAEvaluationVendorRow) -> dict[str, Any]:
    return {
        "vendor_id": str(row.vendor_id),
        "vendor_name": row.vendor_name,
        "document_id": str(row.document_id),
        "document_revision": row.document_revision,
        "rank": row.rank,
        "tied": row.tied,
        **{
            field: _optional(getattr(row, field))
            for field in (
                "hpb",
                "hpj",
                "knb",
                "tkdn_barang",
                "tkdn_jasa",
                "total",
                "tkdn_gabungan",
                "kp_barang",
                "kp_jasa",
                "he_barang",
                "he_jasa",
                "he_gabungan",
                "hea",
                "hea_display",
            )
        },
    }


def _evaluation(db: Session, row: HEAEvaluationRow) -> Evaluation:
    vendors = db.scalars(
        select(HEAEvaluationVendorRow)
        .where(HEAEvaluationVendorRow.evaluation_id == row.id)
        .order_by(HEAEvaluationVendorRow.position)
    )
    return Evaluation(
        id=row.id,
        procurement_id=row.procurement_id,
        status=row.status,
        created_at=row.created_at,
        created_by=Actor(row.created_by_account_id, row.created_by_name),
        rows=tuple(vendors),
        snapshot=row.snapshot,
    )


def result_records(evaluation: Evaluation) -> list[dict[str, Any]]:
    """The ranked Vendors, read from the NUMERIC rows."""
    return [_result_record(row) for row in evaluation.rows]


def list_evaluations(
    db: Session, procurement_id: uuid.UUID | None = None
) -> list[Evaluation]:
    """Newest first."""
    query = select(HEAEvaluationRow).order_by(
        HEAEvaluationRow.created_at.desc(), HEAEvaluationRow.id.desc()
    )
    if procurement_id is not None:
        _procurement(db, procurement_id)
        query = query.where(HEAEvaluationRow.procurement_id == procurement_id)
    rows = list(db.scalars(query))
    if not rows:
        return []
    grouped: dict[uuid.UUID, list[HEAEvaluationVendorRow]] = {r.id: [] for r in rows}
    for vendor in db.scalars(
        select(HEAEvaluationVendorRow)
        .where(HEAEvaluationVendorRow.evaluation_id.in_(grouped))
        .order_by(HEAEvaluationVendorRow.position)
    ):
        grouped[vendor.evaluation_id].append(vendor)
    return [
        Evaluation(
            id=r.id,
            procurement_id=r.procurement_id,
            status=r.status,
            created_at=r.created_at,
            created_by=Actor(r.created_by_account_id, r.created_by_name),
            rows=tuple(grouped[r.id]),
            snapshot=r.snapshot,
        )
        for r in rows
    ]


def get_evaluation(
    db: Session, procurement_id: uuid.UUID, evaluation_id: uuid.UUID
) -> Evaluation:
    _procurement(db, procurement_id)
    row = db.get(HEAEvaluationRow, evaluation_id)
    if row is None or row.procurement_id != procurement_id:
        raise HEAError("EVALUATION_NOT_FOUND", 404)
    return _evaluation(db, row)


ExportKind = Literal["EXCEL", "BERITA_ACARA"]

_EXPORT_SUMMARIES: dict[ExportKind, str] = {
    "EXCEL": "Laporan Excel dibuat",
    "BERITA_ACARA": "Berita Acara dibuat",
}


def record_export(
    db: Session,
    account: Account,
    procurement_id: uuid.UUID,
    evaluation_id: uuid.UUID,
    kind: ExportKind,
) -> None:
    """The file is made in the browser from the saved result; this notes it."""
    get_evaluation(db, procurement_id, evaluation_id)
    activity.record(
        db,
        account,
        module="HEA",
        type="EXPORTED",
        summary=_EXPORT_SUMMARIES[kind],
        procurement_id=procurement_id,
        snapshot_id=evaluation_id,
    )
