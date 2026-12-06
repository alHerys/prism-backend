"""Bank Data OE (DEC-027): OE Historis, Referensi Historis and Bantuan Estimasi.

An OE Historis is uploaded like an OE Pengadaan in stage 1 of the spreadsheet
reader: the browser reads the XLSX and sends the original file with the table
it read. It belongs to no Pengadaan. It is a Draft until confirmed, and is
published once its Fungsi and periode are set; publishing writes one
Referensi Historis per Item Pekerjaan with a Satuan.

The confirmed OE of every Pengadaan is in Bank Data OE too, with the Fungsi of
the Pengadaan and the year (WIB) it was confirmed as periode. Those references
are read from the confirmed rows of the current OE, never copied, so they
follow a replaced or removed OE at once.

Every command records its Aktivitas (module BANK) with the actor from the
session, in the same transaction.

Bantuan Estimasi matches words (DEC-030) and, when they find fewer than three
references and the search is on, offers Acuan Mirip by meaning (DEC-031),
counted in the price only when asked.
"""

import asyncio
import hashlib
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import and_, delete, func, select
from sqlalchemy.orm import Session, aliased

from app.core.database import Database
from app.core.revisions import require_revision
from app.modules.accounts.application.models import Account
from app.modules.activity.application import service as activity
from app.modules.documents.application.ports import OriginalFiles, StorageUnavailable
from app.modules.documents.infrastructure.original_files import original_key
from app.modules.documents.infrastructure.tables import (
    ConfirmedSpreadsheetRow,
    DocumentRow,
    SpreadsheetReviewRow,
)
from app.modules.procurement.application.service import numbering_year
from app.modules.procurement.infrastructure.tables import ProcurementRow

from ..domain import estimate as rules
from ..domain import historical
from ..domain.historical import HistoricalRuleError
from ..infrastructure.tables import HistoricalOERow, HistoricalReferenceRow
from .similar import EmbeddingFailed, SimilarSearch

logger = logging.getLogger("app.bank_data_oe.similar")

Source = Literal["HISTORICAL_OE", "PROCUREMENT_OE"]


class BankError(Exception):
    def __init__(self, code: str, status: int = 422):
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Actor:
    account_id: uuid.UUID
    name: str


@dataclass(frozen=True)
class HistoricalDocument:
    id: uuid.UUID
    filename: str
    byte_size: int
    sha256: str
    sheet_name: str
    warnings: tuple[str, ...]
    item_count: int
    reference_count: int
    function_name: str | None
    period: str | None
    status: str
    revision: int
    acknowledged: bool
    uploaded_at: datetime
    uploaded_by: Actor
    updated_at: datetime
    updated_by: Actor
    confirmed_at: datetime | None
    confirmed_by: Actor | None
    published_at: datetime | None
    published_by: Actor | None


@dataclass(frozen=True)
class HistoricalReference:
    """A Referensi Historis, from an OE Historis or an OE Pengadaan."""

    id: str
    source: Source
    document_id: uuid.UUID
    document_name: str
    procurement_id: uuid.UUID | None
    function_name: str
    period: str
    description: str
    unit: str
    # In `unit`; None when its document leaves it empty.
    volume: Decimal | None
    # Kelompok induk: the uraian of the row directly above the Item, or None.
    group: str | None
    material: Decimal | None
    services: Decimal | None
    location: str


@dataclass(frozen=True)
class Summary:
    reference_count: int
    units: tuple[str, ...]
    draft: int
    confirmed: int
    published: int


@dataclass(frozen=True)
class EstimateResult:
    estimate: rules.Estimate
    # The references priced: by words, then Acuan Mirip when asked for.
    references: tuple[HistoricalReference, ...]
    # The ids of the Acuan Mirip among them.
    similar_ids: frozenset[str]
    # Acuan Mirip found but not priced, waiting for "Pakai acuan mirip".
    similar_candidates: tuple[HistoricalReference, ...]
    # The search by meaning was needed and failed.
    similar_unavailable: bool


@dataclass(frozen=True)
class NewHistorical:
    filename: str
    content_type: str
    content: bytes
    # The browser's reading of the chosen table, already shape-checked.
    sheet: dict[str, Any]


# --- reading ----------------------------------------------------------------


def _actor(account_id: uuid.UUID | None, name: str | None) -> Actor | None:
    return None if account_id is None or name is None else Actor(account_id, name)


def _document(row: HistoricalOERow, reference_count: int) -> HistoricalDocument:
    return HistoricalDocument(
        id=row.id,
        filename=row.original_filename,
        byte_size=row.byte_size,
        sha256=row.sha256,
        sheet_name=row.sheet_name,
        warnings=tuple(row.warnings),
        item_count=row.item_count,
        reference_count=reference_count,
        function_name=row.function_name,
        period=row.period,
        status=row.status,
        revision=row.revision,
        acknowledged=row.acknowledged,
        uploaded_at=row.uploaded_at,
        uploaded_by=Actor(row.uploaded_by_account_id, row.uploaded_by_name),
        updated_at=row.updated_at,
        updated_by=Actor(row.updated_by_account_id, row.updated_by_name),
        confirmed_at=row.confirmed_at,
        confirmed_by=_actor(row.confirmed_by_account_id, row.confirmed_by_name),
        published_at=row.published_at,
        published_by=_actor(row.published_by_account_id, row.published_by_name),
    )


def _reference_counts(db: Session) -> dict[uuid.UUID, int]:
    return dict(
        db.execute(  # pyright: ignore[reportArgumentType]
            select(HistoricalReferenceRow.document_id, func.count()).group_by(
                HistoricalReferenceRow.document_id
            )
        ).all()
    )


def list_documents(db: Session) -> list[HistoricalDocument]:
    """Every OE Historis, newest upload first."""
    counts = _reference_counts(db)
    rows = db.scalars(
        select(HistoricalOERow).order_by(
            HistoricalOERow.uploaded_at.desc(), HistoricalOERow.id
        )
    )
    return [_document(row, counts.get(row.id, 0)) for row in rows]


def _row(db: Session, document_id: uuid.UUID, *, lock=False) -> HistoricalOERow:
    row = db.get(HistoricalOERow, document_id, with_for_update=lock)
    if row is None:
        raise BankError("RESOURCE_NOT_FOUND", 404)
    return row


def get_document(
    db: Session, document_id: uuid.UUID
) -> tuple[HistoricalDocument, list[historical.Item]]:
    """The OE Historis and the Item Pekerjaan its publication writes."""
    row = _row(db, document_id)
    count = db.scalar(
        select(func.count()).where(HistoricalReferenceRow.document_id == row.id)
    )
    return _document(row, count or 0), historical.items_of(row.sheet)


def read_original(
    db: Session, files: OriginalFiles, document_id: uuid.UUID
) -> tuple[HistoricalOERow, bytes]:
    """The original bytes, checked against the size and hash kept at upload."""
    row = _row(db, document_id)
    try:
        content = files.get(row.storage_key, row.byte_size)
    except StorageUnavailable as exc:
        raise BankError("DOCUMENT_CONTENT_UNAVAILABLE", 409) from exc
    if (
        len(content) != row.byte_size
        or hashlib.sha256(content).hexdigest() != row.sha256
    ):
        raise BankError("DOCUMENT_CONTENT_INTEGRITY_FAILED", 409)
    return row, content


def _historical_references(db: Session, unit: str | None) -> list[HistoricalReference]:
    """References of published OE Historis, or those with a spelling of the
    Satuan Standar `unit` (published Satuan are trimmed already, so the Satuan
    index does the search)."""
    query = (
        select(HistoricalReferenceRow, HistoricalOERow.original_filename)
        .join(HistoricalOERow, HistoricalOERow.id == HistoricalReferenceRow.document_id)
        .order_by(
            HistoricalOERow.uploaded_at.desc(),
            HistoricalReferenceRow.document_id,
            HistoricalReferenceRow.position,
        )
    )
    if unit is not None:
        query = query.where(HistoricalReferenceRow.unit.in_(rules.spellings(unit)))
    return [
        HistoricalReference(
            id=str(ref.id),
            source="HISTORICAL_OE",
            document_id=ref.document_id,
            document_name=name,
            procurement_id=None,
            function_name=ref.function_name,
            period=ref.period,
            description=ref.description,
            unit=ref.unit,
            volume=ref.volume,
            group=ref.parent_group,
            material=ref.unit_price_material,
            services=ref.unit_price_services,
            location=ref.location,
        )
        for ref, name in db.execute(query)
    ]


def _procurement_references(db: Session, unit: str | None) -> list[HistoricalReference]:
    """Item Pekerjaan of every current, confirmed OE Pengadaan, or those of the
    Satuan Standar `unit`, with the uraian of their parent row in the same
    revision as Kelompok induk. The Satuan is trimmed as an OE Historis Satuan
    is (`str.strip`), so the filter runs here."""
    parent = aliased(ConfirmedSpreadsheetRow)
    query = (
        select(
            ConfirmedSpreadsheetRow,
            parent.description,
            DocumentRow.original_filename,
            DocumentRow.procurement_id,
            ProcurementRow.function_name,
            SpreadsheetReviewRow.confirmed_at,
            SpreadsheetReviewRow.sheet_name,
        )
        .join(
            SpreadsheetReviewRow,
            SpreadsheetReviewRow.document_id == ConfirmedSpreadsheetRow.document_id,
        )
        .outerjoin(
            parent,
            and_(
                parent.document_id == ConfirmedSpreadsheetRow.document_id,
                parent.revision == ConfirmedSpreadsheetRow.revision,
                parent.row_id == ConfirmedSpreadsheetRow.parent_row_id,
            ),
        )
        .join(DocumentRow, DocumentRow.id == ConfirmedSpreadsheetRow.document_id)
        .join(ProcurementRow, ProcurementRow.id == DocumentRow.procurement_id)
        .where(
            DocumentRow.role == "OE",
            DocumentRow.superseded_by_id.is_(None),
            DocumentRow.removed_at.is_(None),
            SpreadsheetReviewRow.status == "CONFIRMED",
            ConfirmedSpreadsheetRow.kind == "ITEM",
            ConfirmedSpreadsheetRow.unit.is_not(None),
        )
        .order_by(
            SpreadsheetReviewRow.confirmed_at.desc(),
            ConfirmedSpreadsheetRow.document_id,
            ConfirmedSpreadsheetRow.position,
        )
    )
    found = []
    for (
        row,
        parent_uraian,
        name,
        procurement_id,
        function_name,
        confirmed_at,
        sheet,
    ) in db.execute(query):
        assert row.unit is not None and confirmed_at is not None
        satuan = row.unit.strip()
        if not satuan or (unit is not None and rules.standard_unit(satuan) != unit):
            continue
        found.append(
            HistoricalReference(
                id=f"{row.document_id}:{row.position}",
                source="PROCUREMENT_OE",
                document_id=row.document_id,
                document_name=name,
                procurement_id=procurement_id,
                function_name=function_name,
                period=str(numbering_year(confirmed_at)),
                description=row.description,
                unit=satuan,
                volume=row.volume,
                group=historical.group_of(parent_uraian),
                material=row.unit_price_material,
                services=row.unit_price_services,
                location=f"{sheet} · baris {row.source_row}",
            )
        )
    return found


def references(db: Session, unit: str | None = None) -> list[HistoricalReference]:
    """Every Referensi Historis, or those whose Satuan Standar is that of
    `unit`. Each keeps the Satuan its document writes."""
    standard = None if unit is None else rules.standard_unit(unit)
    return _historical_references(db, standard) + _procurement_references(db, standard)


def summary(db: Session) -> Summary:
    found = references(db)
    statuses = dict(
        db.execute(  # pyright: ignore[reportArgumentType]
            select(HistoricalOERow.status, func.count()).group_by(
                HistoricalOERow.status
            )
        ).all()
    )
    standards = {rules.standard_unit(r.unit) for r in found}
    return Summary(
        reference_count=len(found),
        units=tuple(sorted(standards, key=lambda u: (u.lower(), u))),
        draft=statuses.get("DRAFT", 0),
        confirmed=statuses.get("CONFIRMED", 0),
        published=statuses.get("PUBLISHED", 0),
    )


def _read_references(database: Database, unit: str) -> list[HistoricalReference]:
    """`references` in a transaction of its own, ended before any embedding."""
    with database.transaction() as db:
        return references(db, unit)


async def estimate(
    database: Database,
    search: SimilarSearch | None,
    description: str,
    unit: str,
    quantity: str,
    *,
    use_similar: bool = False,
) -> EstimateResult:
    """Bantuan Estimasi for one Item Pekerjaan, searched by the Satuan Standar
    of `unit`. Acuan Mirip are offered, or priced with `use_similar`, while
    `search` is on; when it fails the price stands on words alone. Reading
    only: nothing is saved but the vectors the search keeps."""
    try:
        rules.quantity_of(quantity)
    except rules.EstimateError as exc:
        raise BankError(exc.code) from exc
    wanted = rules.standard_unit(unit)
    candidates = await asyncio.to_thread(_read_references, database, wanted)
    by_key = {r.id: r for r in candidates}
    every = [
        rules.Reference(r.id, r.description, r.unit, r.material, r.services)
        for r in candidates
    ]
    found = rules.matching(every, description, wanted)
    similar: list[rules.Reference] = []
    unavailable = False
    if search is not None:
        taken = {r.key for r in found}
        try:
            similar = await search.find(
                description, found, [r for r in every if r.key not in taken]
            )
        except EmbeddingFailed as exc:
            # The code only: never the uraian.
            logger.warning("SIMILAR_SEARCH_FAILED code=%s", exc.code)
            unavailable = True
    used = found + similar if use_similar else found
    return EstimateResult(
        estimate=rules.priced(used, wanted, quantity),
        references=tuple(by_key[r.key] for r in used),
        similar_ids=frozenset(r.key for r in similar),
        similar_candidates=() if use_similar else tuple(by_key[r.key] for r in similar),
        similar_unavailable=unavailable,
    )


# --- commands ---------------------------------------------------------------


def _already_in_bank(db: Session, sha256: str) -> bool:
    """The same contents are an OE Historis or a confirmed, current OE
    Pengadaan already."""
    if db.scalar(select(HistoricalOERow.id).where(HistoricalOERow.sha256 == sha256)):
        return True
    return (
        db.scalar(
            select(DocumentRow.id)
            .join(
                SpreadsheetReviewRow, SpreadsheetReviewRow.document_id == DocumentRow.id
            )
            .where(
                DocumentRow.sha256 == sha256,
                DocumentRow.role == "OE",
                DocumentRow.superseded_by_id.is_(None),
                DocumentRow.removed_at.is_(None),
                SpreadsheetReviewRow.status == "CONFIRMED",
            )
            .limit(1)
        )
        is not None
    )


def _lock_uploads(db: Session) -> None:
    """One upload at a time decides "Sudah ada", so two uploads of the same
    file never both pass the check."""
    db.execute(select(func.pg_advisory_xact_lock(0x42414E4B)))


def _add_draft(
    db: Session, account: Account, files: OriginalFiles, new: NewHistorical
) -> uuid.UUID:
    """Stores one file and its table as a Draft; the caller holds the lock."""
    sha256 = hashlib.sha256(new.content).hexdigest()
    if _already_in_bank(db, sha256):
        raise BankError("ALREADY_IN_BANK", 409)
    document_id = uuid.uuid4()
    key = original_key(document_id, "xlsx")
    try:
        # Written before the row: a failed commit leaves an unreferenced file,
        # never a row without its file.
        files.put(key, new.content, new.content_type)
    except StorageUnavailable as exc:
        raise BankError("DOCUMENT_STORAGE_FAILED", 503) from exc
    items = historical.items_of(new.sheet)
    db.add(
        HistoricalOERow(
            id=document_id,
            original_filename=new.filename,
            content_type=new.content_type,
            byte_size=len(new.content),
            sha256=sha256,
            storage_key=key,
            sheet=new.sheet,
            sheet_name=new.sheet["name"],
            warnings=list(new.sheet["warnings"]),
            item_count=len(items),
            # The Fungsi the kop names exactly; otherwise the Evaluator picks it.
            function_name=historical.kop_fungsi(new.sheet.get("heading")),
            period=None,
            status="DRAFT",
            revision=1,
            acknowledged=False,
            uploaded_by_account_id=account.id,
            uploaded_by_name=account.name,
            updated_by_account_id=account.id,
            updated_by_name=account.name,
        )
    )
    db.flush()
    return document_id


def upload(
    db: Session, account: Account, files: OriginalFiles, new: NewHistorical
) -> uuid.UUID:
    """Stores the file and its table as a Draft; returns its id."""
    _lock_uploads(db)
    document_id = _add_draft(db, account, files, new)
    activity.record(
        db,
        account,
        module="BANK",
        type="UPLOADED",
        summary=f"{new.filename} selesai dibaca",
        details={"document_id": str(document_id)},
    )
    return document_id


def take_from_folder(
    db: Session, account: Account, files: OriginalFiles, drafts: list[NewHistorical]
) -> list[uuid.UUID]:
    """Each OE taken from a Drive folder becomes one Draft, all or nothing:
    one whose contents entered Bank Data OE since the check fails them all."""
    _lock_uploads(db)
    taken = []
    for new in drafts:
        document_id = _add_draft(db, account, files, new)
        activity.record(
            db,
            account,
            module="BANK",
            type="UPLOADED",
            summary=f"{new.filename} diambil dari Folder Drive",
            details={"document_id": str(document_id), "source": "DRIVE"},
        )
        taken.append(document_id)
    return taken


def in_bank(db: Session, hashes: Iterable[str]) -> set[str]:
    """The contents among `hashes` that Bank Data OE has already ("Sudah ada")."""
    return {sha256 for sha256 in set(hashes) if _already_in_bank(db, sha256)}


def _touch(row: HistoricalOERow, account: Account, now: datetime) -> None:
    row.revision += 1
    row.updated_at = now
    row.updated_by_account_id = account.id
    row.updated_by_name = account.name


def set_metadata(
    db: Session,
    account: Account,
    document_id: uuid.UUID,
    expected_revision: int,
    function_name: str,
    period: str,
) -> bool:
    """Sets the Fungsi and periode. A change makes the OE Historis a Draft again
    and takes its references out of Bank Data OE until it is published again.
    `False` when nothing changed."""
    row = _row(db, document_id, lock=True)
    require_revision(row.revision, expected_revision)
    try:
        fungsi, year = historical.checked_metadata(function_name, period)
    except HistoricalRuleError as exc:
        raise BankError(exc.code, exc.status) from exc
    if row.function_name == fungsi and row.period == year:
        return False
    row.function_name = fungsi
    row.period = year
    row.status = "DRAFT"
    row.acknowledged = False
    row.confirmed_at = None
    row.confirmed_by_account_id = None
    row.confirmed_by_name = None
    row.published_at = None
    row.published_by_account_id = None
    row.published_by_name = None
    _touch(row, account, datetime.now(UTC))
    db.execute(
        delete(HistoricalReferenceRow).where(
            HistoricalReferenceRow.document_id == document_id
        )
    )
    db.flush()
    activity.record(
        db,
        account,
        module="BANK",
        type="CORRECTED",
        summary=f"Fungsi dan periode {row.original_filename} disimpan",
        details={
            "document_id": str(document_id),
            "revision": row.revision,
            "function_name": fungsi,
            "period": year,
        },
    )
    return True


def confirm(
    db: Session,
    account: Account,
    document_id: uuid.UUID,
    expected_revision: int,
    acknowledged: bool,
) -> bool:
    """Confirms a Draft; its source warnings need acknowledging. `False` when it
    is confirmed or published already."""
    row = _row(db, document_id, lock=True)
    require_revision(row.revision, expected_revision)
    if row.status != "DRAFT":
        return False
    if row.warnings and not acknowledged:
        raise BankError("WARNING_REQUIRED")
    now = datetime.now(UTC)
    row.status = "CONFIRMED"
    row.acknowledged = acknowledged
    row.confirmed_at = now
    row.confirmed_by_account_id = account.id
    row.confirmed_by_name = account.name
    _touch(row, account, now)
    db.flush()
    activity.record(
        db,
        account,
        module="BANK",
        type="CONFIRMED",
        summary=f"{row.original_filename} dikonfirmasi",
        details={"document_id": str(document_id), "revision": row.revision},
    )
    return True


def _reference_rows(row: HistoricalOERow) -> Iterable[HistoricalReferenceRow]:
    assert row.function_name is not None and row.period is not None
    for item in historical.items_of(row.sheet):
        yield HistoricalReferenceRow(
            document_id=row.id,
            position=item.position,
            description=item.description,
            unit=item.unit,
            volume=item.volume,
            parent_group=item.group,
            unit_price_material=item.material,
            unit_price_services=item.services,
            function_name=row.function_name,
            period=row.period,
            location=item.location[:400],
        )


def publish(
    db: Session, account: Account, document_id: uuid.UUID, expected_revision: int
) -> None:
    """Publishes a confirmed OE Historis with its Fungsi and periode: each Item
    Pekerjaan with a Satuan becomes one Referensi Historis."""
    row = _row(db, document_id, lock=True)
    require_revision(row.revision, expected_revision)
    try:
        historical.require_publishable(row.status, row.function_name, row.period)
    except HistoricalRuleError as exc:
        raise BankError(exc.code, exc.status) from exc
    now = datetime.now(UTC)
    row.status = "PUBLISHED"
    row.published_at = now
    row.published_by_account_id = account.id
    row.published_by_name = account.name
    _touch(row, account, now)
    db.execute(
        delete(HistoricalReferenceRow).where(
            HistoricalReferenceRow.document_id == document_id
        )
    )
    db.add_all(_reference_rows(row))
    db.flush()
    activity.record(
        db,
        account,
        module="BANK",
        type="PUBLISHED",
        summary=f"{row.original_filename} dipublikasikan",
        details={
            "document_id": str(document_id),
            "revision": row.revision,
            "references": row.item_count,
        },
    )
