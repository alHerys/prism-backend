"""OE Workspace (DEC-027): one Draft OE per Pengadaan, kept on the server.

The Draft starts with the first work saved; an empty tree without a Draft
keeps nothing. It is refused while the Pengadaan has an uploaded OE, and while
it is a Draft no OE can be uploaded or taken from Drive for that Pengadaan.
Selesaikan OE installs the XLSX the page wrote from the tree as the OE
Pengadaan, confirmed, in one transaction with the Draft becoming Selesai, so
a failure leaves nothing changed. The confirmed OE enters Bank Data OE as any
confirmed OE Pengadaan does (`service._procurement_references`).

The status (Belum ada, Draft, Selesai, Diunggah) is read from the Draft and
the current OE together, so a finished OE that is replaced or removed changes
it at once without touching the Draft.

Every Pengadaan command takes the Pengadaan row first, so a save, a finish and
an OE upload of one Pengadaan run one after another.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.revisions import RevisionConflict, require_revision
from app.modules.accounts.application.models import Account
from app.modules.activity.application import service as activity
from app.modules.documents.application import spreadsheets
from app.modules.documents.application.ports import OriginalFiles
from app.modules.documents.contracts import DocumentRole
from app.modules.documents.infrastructure.tables import DocumentRow
from app.modules.price_deviation.application import stored as price_deviation
from app.modules.procurement.application import service as procurement
from app.modules.procurement.infrastructure.tables import ProcurementRow

from ..domain import workspace as rules
from ..domain.workspace import OeStatus, WorkspaceRuleError
from ..infrastructure.tables import OEWorkspaceDraftRow
from .service import Actor, BankError


@dataclass(frozen=True)
class Draft:
    status: str  # DRAFT or DONE
    revision: int
    tree: list[dict[str, Any]]
    created_at: datetime
    created_by: Actor
    updated_at: datetime
    updated_by: Actor
    document_id: uuid.UUID | None
    prices: dict[str, dict[str, str]] | None
    finished_at: datetime | None
    finished_by: Actor | None


@dataclass(frozen=True)
class Workspace:
    procurement_id: uuid.UUID
    oe_status: OeStatus
    # Only while the status is Draft or Selesai.
    draft: Draft | None


@dataclass(frozen=True)
class FinishedFile:
    filename: str
    content_type: str
    content: bytes
    # The browser's reading of the XLSX it wrote, already shape-checked.
    sheet: dict[str, Any]


def _current_oes(
    db: Session, procurement_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    ids = list(procurement_ids)
    if not ids:
        return {}
    return dict(
        db.execute(  # pyright: ignore[reportArgumentType]
            select(DocumentRow.procurement_id, DocumentRow.id).where(
                DocumentRow.procurement_id.in_(ids),
                DocumentRow.role == DocumentRole.OE,
                DocumentRow.superseded_by_id.is_(None),
                DocumentRow.removed_at.is_(None),
            )
        ).all()
    )


def oe_statuses(
    db: Session, procurement_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, OeStatus]:
    """The OE status of each of these Pengadaan, for the Pengadaan list."""
    ids = list(procurement_ids)
    if not ids:
        return {}
    current = _current_oes(db, ids)
    drafts = {
        row.procurement_id: row
        for row in db.scalars(
            select(OEWorkspaceDraftRow).where(
                OEWorkspaceDraftRow.procurement_id.in_(ids)
            )
        )
    }
    found: dict[uuid.UUID, OeStatus] = {}
    for procurement_id in ids:
        draft = drafts.get(procurement_id)
        found[procurement_id] = rules.oe_status(
            draft.status if draft else None,
            draft.document_id if draft else None,
            current.get(procurement_id),
        )
    return found


def _state(
    db: Session, procurement_id: uuid.UUID, *, lock: bool
) -> tuple[OEWorkspaceDraftRow | None, OeStatus]:
    if lock:
        procurement.require_procurement(db, procurement_id, lock=True)
    else:
        procurement.require_procurement(db, procurement_id)
    row = db.get(OEWorkspaceDraftRow, procurement_id, with_for_update=lock)
    current = _current_oes(db, [procurement_id]).get(procurement_id)
    status = rules.oe_status(
        row.status if row else None, row.document_id if row else None, current
    )
    return row, status


def _actor(account_id: uuid.UUID | None, name: str | None) -> Actor | None:
    return None if account_id is None or name is None else Actor(account_id, name)


def _workspace(
    procurement_id: uuid.UUID, row: OEWorkspaceDraftRow | None, status: OeStatus
) -> Workspace:
    if row is None or status not in ("draft", "done"):
        return Workspace(procurement_id, status, None)
    return Workspace(
        procurement_id,
        status,
        Draft(
            status=row.status,
            revision=row.revision,
            tree=rules.read_tree(row.tree),
            created_at=row.created_at,
            created_by=Actor(row.created_by_account_id, row.created_by_name),
            updated_at=row.updated_at,
            updated_by=Actor(row.updated_by_account_id, row.updated_by_name),
            document_id=row.document_id,
            prices=row.prices,
            finished_at=row.finished_at,
            finished_by=_actor(row.finished_by_account_id, row.finished_by_name),
        ),
    )


def get(db: Session, procurement_id: uuid.UUID) -> Workspace:
    row, status = _state(db, procurement_id, lock=False)
    return _workspace(procurement_id, row, status)


def _openable(status: OeStatus) -> None:
    if status == "uploaded":
        raise BankError("OE_UPLOADED", 409)
    if status == "done":
        raise BankError("OE_DONE", 409)


def _checked(tree: Any) -> list[dict[str, Any]]:
    try:
        return rules.checked_tree(tree)
    except WorkspaceRuleError as exc:
        raise BankError(exc.code, exc.status) from exc


def _save(
    db: Session,
    account: Account,
    procurement_id: uuid.UUID,
    expected_revision: int | None,
    tree: list[dict[str, Any]],
) -> tuple[OEWorkspaceDraftRow | None, OeStatus]:
    """Keeps a checked tree on a Pengadaan whose row is locked. With no Draft
    the page sends no revision; with one, the revision it saw."""
    row, status = _state(db, procurement_id, lock=True)
    _openable(status)
    now = datetime.now(UTC)
    if status == "none":
        if expected_revision is not None:
            # The Draft the page saw was deleted meanwhile.
            raise RevisionConflict(row.revision if row else 0, expected_revision)
        if not tree:
            return row, status
        if row is None:
            row = OEWorkspaceDraftRow(procurement_id=procurement_id, revision=1)
            db.add(row)
        else:
            # A finished OE whose OE Pengadaan was removed: a new Draft.
            row.revision += 1
        row.status = "DRAFT"
        row.tree = tree
        row.created_at = now
        row.created_by_account_id = account.id
        row.created_by_name = account.name
        row.document_id = None
        row.prices = None
        row.finished_at = None
        row.finished_by_account_id = None
        row.finished_by_name = None
    else:
        assert row is not None
        if expected_revision is None:
            raise RevisionConflict(row.revision, 0)
        require_revision(row.revision, expected_revision)
        if rules.read_tree(row.tree) == tree:
            return row, status
        row.revision += 1
        row.tree = tree
    row.updated_at = now
    row.updated_by_account_id = account.id
    row.updated_by_name = account.name
    db.flush()
    return row, "draft"


def save(
    db: Session,
    account: Account,
    procurement_id: uuid.UUID,
    expected_revision: int | None,
    tree: Any,
) -> Workspace:
    """Keeps the OE Workspace tree; an empty tree starts no Draft."""
    kept = _checked(tree)
    row, status = _save(db, account, procurement_id, expected_revision, kept)
    return _workspace(procurement_id, row, status)


def discard(
    db: Session, account: Account, procurement_id: uuid.UUID, expected_revision: int
) -> Workspace:
    """ "Hapus draft": the Pengadaan is Belum ada again."""
    row, status = _state(db, procurement_id, lock=True)
    _openable(status)
    if row is None or status != "draft":
        raise BankError("RESOURCE_NOT_FOUND", 404)
    require_revision(row.revision, expected_revision)
    db.delete(row)
    db.flush()
    name = db.get_one(ProcurementRow, procurement_id).name
    activity.record(
        db,
        account,
        module="BANK",
        type="REMOVED",
        summary=f"Draft OE {name} dihapus",
        procurement_id=procurement_id,
        details={"revision": expected_revision},
    )
    return Workspace(procurement_id, "none", None)


def require_no_draft(db: Session, procurement_id: uuid.UUID) -> None:
    """Refuses an OE for a Pengadaan whose OE is being drawn up in OE
    Workspace, uploaded or taken from Drive. Takes the Pengadaan row, as the
    upload does next, so a Draft cannot start in between."""
    _, status = _state(db, procurement_id, lock=True)
    if status == "draft":
        raise BankError("OE_WORKSPACE_DRAFT", 409)


def finish(
    db: Session,
    account: Account,
    files: OriginalFiles,
    procurement_id: uuid.UUID,
    expected_revision: int | None,
    tree: Any,
    prices: Any,
    written: FinishedFile,
) -> Workspace:
    """Selesaikan OE: keeps the tree, installs the XLSX as the OE Pengadaan and
    confirms it, and makes the Draft Selesai with the harga it was finished
    with. Refused `OE_UNPRICED` while an Item has no harga, and
    `WARNING_REQUIRED` when the written file reads with warnings. One
    transaction: when any step fails nothing is kept."""
    try:
        oe = rules.finished_oe(tree, prices)
    except WorkspaceRuleError as exc:
        raise BankError(exc.code, exc.status) from exc
    row, _ = _save(db, account, procurement_id, expected_revision, oe.tree)
    assert row is not None  # a tree with an Item is never empty
    document_id = spreadsheets.upload(
        db,
        account,
        files,
        spreadsheets.NewSpreadsheet(
            procurement_id=procurement_id,
            role=DocumentRole.OE,
            vendor_id=None,
            filename=written.filename,
            extension="xlsx",
            content_type=written.content_type,
            content=written.content,
            sheet=written.sheet,
        ),
    )
    # The written file is not edited; source warnings are not acknowledged
    # for the Evaluator.
    spreadsheets.confirm(db, account, procurement_id, document_id, 1, [], False)
    price_deviation.recalculate(db, account, procurement_id)
    now = datetime.now(UTC)
    row.status = "DONE"
    row.revision += 1
    row.document_id = document_id
    row.prices = oe.prices
    row.finished_at = now
    row.finished_by_account_id = account.id
    row.finished_by_name = account.name
    row.updated_at = now
    row.updated_by_account_id = account.id
    row.updated_by_name = account.name
    db.flush()
    activity.record(
        db,
        account,
        module="BANK",
        type="COMPLETED",
        summary=f"OE {written.filename} diselesaikan di OE Workspace",
        procurement_id=procurement_id,
        details={
            "document_id": str(document_id),
            "revision": row.revision,
            "items": len(oe.prices),
        },
    )
    return _workspace(procurement_id, row, "done")
