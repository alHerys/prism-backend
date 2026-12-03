"""Folder Pengadaan records in PostgreSQL: checks, the files kept from them,
pengambilan (review batches) and the folder each Pengadaan is linked to.

Everything here runs inside one database transaction; the reading of Drive
itself is in `checks.py`. Every Akun sees every Pengadaan (DEC-026).
"""

from __future__ import annotations

import dataclasses
import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.modules.accounts.application.models import Account
from app.modules.documents.application.ports import OriginalFiles, StorageUnavailable
from app.modules.documents.infrastructure.tables import (
    DocumentRow,
    FormA5ReviewRow,
    SpreadsheetReviewRow,
)
from app.modules.procurement.application import service as procurement
from app.modules.procurement.infrastructure.tables import ProcurementRow, VendorRow

from ..contracts import DriveItem, Shortcut
from ..domain.links import folder_url
from ..domain.preview import taken_files, vendor_key
from ..infrastructure.tables import (
    DriveCheckRow,
    DriveFileRow,
    DriveFolderLinkRow,
    DriveTakeItemRow,
    DriveTakeRow,
)

API_PREFIX = "/api"
# A running check whose process has not written for this long has died.
STALE_AFTER = timedelta(minutes=5)


class DriveError(Exception):
    def __init__(self, code: str, status: int = 422):
        self.code = code
        self.status = status
        super().__init__(code)


def source_url(file_id: uuid.UUID) -> str:
    return f"{API_PREFIX}/drive/files/{file_id}/content"


# --- checks -------------------------------------------------------------------


# Where a readable file stood at the last pengambilan ("Periksa lagi").
Before = Literal["NEW", "CHANGED", "NOT_READ", "NOT_CHOSEN", "READ"]
# A chosen file not read for a reason trying again may mend: it shows "Berkas
# belum bisa dibaca." with Coba lagi, and is "Belum terbaca" at "Periksa lagi".
NOT_READ_PROBLEMS = ("NOT_READ", "NOT_DOWNLOADABLE", "CHANGED_WHILE_READING")


def failed(entry: dict[str, Any]) -> bool:
    """A FolderFile of a chosen file that was not read and may be read again."""
    return bool(entry.get("not_read")) or entry["problem"] in NOT_READ_PROBLEMS


@dataclass(frozen=True)
class Baseline:
    """What a "Periksa lagi" compares with: the folder at that pengambilan,
    `{id: {version, state}}`."""

    take_id: uuid.UUID
    entries: dict[str, dict[str, str]]

    def before(self, item_id: str, version: str | None) -> Before:
        """NEW, CHANGED, NOT_READ (chosen and not read), NOT_CHOSEN, or READ
        (read and unchanged). A file not chosen stays so, changed or not."""
        entry = self.entries.get(item_id)
        if entry is None:
            return "NEW"
        # Checks before the choice of files read every file they listed.
        state = entry.get("state", "READ")
        if state in ("NOT_CHOSEN", "NOT_READ"):
            return state
        return "READ" if entry["version"] == version else "CHANGED"


@dataclass(frozen=True)
class ListedItem:
    """An item of a listed Folder Pengadaan (§19.1)."""

    item: DriveItem
    format: str
    # The version "Periksa lagi" compares: a shortcut's target's.
    version: str
    readable: bool
    before: Before | None
    chosen: bool

    def data(self) -> dict[str, Any]:
        return {
            "item": dataclasses.asdict(self.item),
            "format": self.format,
            "version": self.version,
            "readable": self.readable,
            "before": self.before,
            "chosen": self.chosen,
        }

    @staticmethod
    def of(data: dict[str, Any]) -> ListedItem:
        item = data["item"]
        shortcut = item.get("shortcut")
        return ListedItem(
            item=DriveItem(
                **{**item, "shortcut": Shortcut(**shortcut) if shortcut else None}
            ),
            format=data["format"],
            version=data["version"],
            readable=data["readable"],
            before=data["before"],
            chosen=data["chosen"],
        )

    def shown(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": self.item.id,
            "name": self.item.name,
            "format": self.format,
            "readable": self.readable,
            "chosen": self.chosen,
        }
        if self.before is not None:
            entry["before"] = self.before
        return entry


@dataclass(frozen=True)
class Chosen:
    """What reading the chosen files of a check needs."""

    folder_id: str
    folder_name: str
    items: list[ListedItem]
    file_ids: list[str]
    # Coba lagi: the answer and the listing of the reading before.
    files: list[dict[str, Any]]
    listing: list[dict[str, Any]]


def start_check(
    db: Session,
    account: Account,
    procurement_id: uuid.UUID,
    link: str,
    since_take_id: uuid.UUID | None,
    *,
    failed: str | None = None,
) -> tuple[uuid.UUID, Baseline | None]:
    """Records a check: RUNNING, or FAILED at once when the link or the server
    settings already decide it (no Drive call)."""
    procurement.require_procurement(db, procurement_id)
    baseline = None
    if since_take_id is not None:
        take = db.get(DriveTakeRow, since_take_id)
        if take is None or take.procurement_id != procurement_id:
            raise DriveError("DRIVE_TAKE_NOT_FOUND", 404)
        check = db.get(DriveCheckRow, take.check_id)
        assert check is not None and check.listing is not None
        baseline = Baseline(take.id, {entry["id"]: entry for entry in check.listing})
    row = DriveCheckRow(
        procurement_id=procurement_id,
        link=link.strip()[:2000],
        since_take_id=since_take_id,
        status="FAILED" if failed else "RUNNING",
        error_code=failed,
        read_count=0,
        total_count=0,
        created_by_account_id=account.id,
        created_by_name=account.name,
        finished_at=datetime.now(UTC) if failed else None,
    )
    db.add(row)
    db.flush()
    return row.id, baseline


def record_progress(
    db: Session,
    check_id: uuid.UUID,
    read: int,
    total: int,
    files: list[dict[str, Any]] | None = None,
) -> bool:
    """False when the check is no longer running (Batal, or found dead)."""
    result = db.execute(
        update(DriveCheckRow)
        .where(DriveCheckRow.id == check_id, DriveCheckRow.status == "RUNNING")
        .values(
            read_count=read,
            total_count=total,
            reading=files,
            heartbeat_at=datetime.now(UTC),
        )
    )
    return result.rowcount == 1  # pyright: ignore[reportAttributeAccessIssue]


def finish_listing(
    db: Session,
    check_id: uuid.UUID,
    *,
    folder_id: str,
    folder_name: str,
    items: list[ListedItem],
) -> bool:
    """The folder is listed; the check waits for the Evaluator's choice.
    False when it was cancelled meanwhile."""
    row = db.get(DriveCheckRow, check_id, with_for_update=True)
    if row is None or row.status != "RUNNING":
        return False
    row.status = "LISTED"
    row.folder_id = folder_id
    row.folder_name = folder_name[:1000]
    row.items = [item.data() for item in items]
    row.heartbeat_at = datetime.now(UTC)
    return True


def choose(
    db: Session, procurement_id: uuid.UUID, check_id: uuid.UUID, file_ids: list[str]
) -> Chosen:
    """ "Baca N berkas", or Coba lagi on files of a finished check: the check
    runs again on these files only."""
    row = _check_of(db, procurement_id, check_id, lock=True)
    if row.status not in ("LISTED", "READY") or row.items is None:
        raise DriveError("DRIVE_CHECK_NOT_READY", 409)
    if row.status == "READY" and db.scalar(
        select(DriveTakeRow.id).where(DriveTakeRow.check_id == row.id)
    ):
        raise DriveError("DRIVE_CHECK_TAKEN", 409)
    items = [ListedItem.of(data) for data in row.items]
    readable = {item.item.id for item in items if item.readable}
    wanted = set(file_ids)
    if not wanted:
        raise DriveError("NOTHING_CHOSEN")
    if not wanted <= readable:
        raise DriveError("DRIVE_FILE_NOT_LISTED")
    if row.status == "READY" and not wanted <= {
        entry["id"] for entry in row.files or [] if failed(entry)
    }:
        # Coba lagi reads again only files that could not be read.
        raise DriveError("DRIVE_FILE_NOT_FAILED")
    assert row.folder_id is not None and row.folder_name is not None
    chosen = Chosen(
        folder_id=row.folder_id,
        folder_name=row.folder_name,
        items=items,
        file_ids=[item.item.id for item in items if item.item.id in wanted],
        files=list(row.files or []) if row.status == "READY" else [],
        listing=list(row.listing or []) if row.status == "READY" else [],
    )
    row.status = "RUNNING"
    row.read_count = 0
    row.total_count = len(chosen.file_ids)
    row.reading = None
    row.finished_at = None
    row.heartbeat_at = datetime.now(UTC)
    return chosen


def earlier_readings(db: Session, procurement_id: uuid.UUID) -> dict[str, Any]:
    """What checks of this Pengadaan read before, by SHA-256 of the bytes:
    the listing entries that keep a Form A5 candidate (`form_a5`, null when
    nothing was found) or the Vendor the AI named (`vendor_found`), newest
    first. A file chosen again is not sent to a reader again."""
    readings: dict[str, Any] = {}
    for listing in db.scalars(
        select(DriveCheckRow.listing)
        .where(
            DriveCheckRow.procurement_id == procurement_id,
            DriveCheckRow.status == "READY",
        )
        .order_by(DriveCheckRow.finished_at.desc())
    ):
        for entry in listing or []:
            if entry.get("sha256"):
                readings.setdefault(entry["sha256"], entry)
    return readings


def fail_check(db: Session, check_id: uuid.UUID, code: str) -> None:
    """A check that stopped answers FAILED; Coba lagi on an answered check
    (it has `files`) that stopped leaves that answer as it was."""
    running = (DriveCheckRow.id == check_id, DriveCheckRow.status == "RUNNING")
    db.execute(
        update(DriveCheckRow)
        .where(*running, DriveCheckRow.files.is_(None))
        .values(status="FAILED", error_code=code, finished_at=datetime.now(UTC))
    )
    db.execute(
        update(DriveCheckRow)
        .where(*running, DriveCheckRow.files.is_not(None))
        .values(status="READY", reading=None, finished_at=datetime.now(UTC))
    )


def cancel_check(db: Session, procurement_id: uuid.UUID, check_id: uuid.UUID) -> None:
    """Batal. On Coba lagi it only stops that reading: the answer stays."""
    row = _check_of(db, procurement_id, check_id)
    if row.status == "RUNNING" and row.files is not None:
        row.status = "READY"
        row.reading = None
        row.finished_at = datetime.now(UTC)
    elif row.status in ("RUNNING", "LISTED"):
        row.status = "CANCELLED"
        row.finished_at = datetime.now(UTC)


@dataclass(frozen=True)
class Presence:
    """The documents a Pengadaan has now, for `already_present`."""

    has_oe: bool
    vendor_documents: dict[str, set[str]]
    vendor_names: tuple[str, ...]
    sha256: set[str]

    def present(self, role: str, vendor: str | None, sha256: str | None) -> bool:
        if sha256 is not None and sha256 in self.sha256:
            return True
        if role == "OE":
            return self.has_oe
        if role in ("FORM_A5", "VENDOR_BID") and vendor:
            return role in self.vendor_documents.get(vendor_key(vendor), set())
        return False


def presence(db: Session, procurement_id: uuid.UUID) -> Presence:
    current = list(
        db.execute(
            select(DocumentRow.role, DocumentRow.sha256, VendorRow.name)
            .outerjoin(VendorRow, VendorRow.id == DocumentRow.vendor_id)
            .where(
                DocumentRow.procurement_id == procurement_id,
                DocumentRow.superseded_by_id.is_(None),
                DocumentRow.removed_at.is_(None),
            )
        )
    )
    documents: dict[str, set[str]] = {}
    for role, _, name in current:
        if name is not None:
            documents.setdefault(vendor_key(name), set()).add(role)
    names = tuple(
        db.scalars(
            select(VendorRow.name)
            .where(VendorRow.procurement_id == procurement_id)
            .order_by(VendorRow.created_at)
        )
    )
    return Presence(
        has_oe=any(role == "OE" for role, _, _ in current),
        vendor_documents=documents,
        vendor_names=names,
        sha256={sha for _, sha, _ in current},
    )


@dataclass(frozen=True)
class KeptFile:
    """Bytes of a folder file to keep, by the index of its entry in `files`."""

    index: int
    extension: str
    content_type: str
    content: bytes
    # False keeps the bytes (and the reading that goes with them) without
    # offering them: a workbook read and found to be no input.
    served: bool = True


def finish_check(
    db: Session,
    files_store: OriginalFiles,
    check_id: uuid.UUID,
    *,
    folder_id: str,
    folder_name: str,
    listing: list[dict[str, str]],
    files: list[dict[str, Any]],
    kept: list[KeptFile],
) -> bool:
    """Stores the kept bytes and the answer. False when the check was
    cancelled meanwhile; nothing is answered then."""
    row = db.get(DriveCheckRow, check_id, with_for_update=True)
    if row is None or row.status != "RUNNING":
        return False
    for entry in kept:
        file = files[entry.index]
        file_id = uuid.uuid4()
        key = f"drive/{file_id}/original.{entry.extension}"
        try:
            # Written before the rows, as document uploads are.
            files_store.put(key, entry.content, entry.content_type)
        except StorageUnavailable as exc:
            raise DriveError("DOCUMENT_STORAGE_FAILED", 503) from exc
        db.add(
            DriveFileRow(
                id=file_id,
                check_id=check_id,
                procurement_id=row.procurement_id,
                drive_file_id=file["id"],
                version=file["version"],
                name=file["name"][:1000],
                extension=entry.extension,
                content_type=entry.content_type,
                byte_size=len(entry.content),
                sha256=hashlib.sha256(entry.content).hexdigest(),
                storage_key=key,
            )
        )
        if entry.served:
            file["source_url"] = source_url(file_id)
    row.status = "READY"
    row.reading = None
    row.folder_id = folder_id
    row.folder_name = folder_name[:1000]
    row.listing = listing
    row.files = files
    row.read_count = row.total_count
    row.finished_at = datetime.now(UTC)
    db.flush()
    return True


def _check_of(
    db: Session, procurement_id: uuid.UUID, check_id: uuid.UUID, *, lock=False
) -> DriveCheckRow:
    procurement.require_procurement(db, procurement_id)
    row = db.get(DriveCheckRow, check_id, with_for_update=lock)
    if row is None or row.procurement_id != procurement_id:
        raise DriveError("DRIVE_CHECK_NOT_FOUND", 404)
    return row


def _used_by(
    db: Session, procurement_id: uuid.UUID, folder_id: str
) -> list[dict[str, str]]:
    rows = db.execute(
        select(ProcurementRow.id, ProcurementRow.name)
        .join(
            DriveFolderLinkRow, DriveFolderLinkRow.procurement_id == ProcurementRow.id
        )
        .where(
            DriveFolderLinkRow.folder_id == folder_id,
            ProcurementRow.id != procurement_id,
        )
        .order_by(ProcurementRow.created_at)
    )
    return [{"procurement_id": str(pid), "name": name} for pid, name in rows]


def read_check(
    db: Session, procurement_id: uuid.UUID, check_id: uuid.UUID
) -> dict[str, Any]:
    """A running check's progress, or its FolderCheck (§19.1)."""
    row = _check_of(db, procurement_id, check_id)
    answer = check_answer(db, row)
    if answer["status"] in ("READY", "LISTED"):
        assert row.folder_id is not None
        answer["used_by"] = _used_by(db, procurement_id, row.folder_id)
    return answer


def check_answer(db: Session, row: DriveCheckRow) -> dict[str, Any]:
    """A running check's progress, or the folder and files it answered."""
    if row.status == "RUNNING" and datetime.now(UTC) - row.heartbeat_at > STALE_AFTER:
        # Its process stopped (restart, crash): nothing was kept.
        fail_check(db, row.id, "CHECK_INTERRUPTED")
        db.refresh(row)
    if row.status == "RUNNING":
        progress: dict[str, Any] = {"read": row.read_count, "total": row.total_count}
        if row.reading is not None:
            progress["files"] = row.reading
        return {"status": "RUNNING", "check_id": str(row.id), "progress": progress}
    if row.status == "LISTED":
        assert row.folder_id is not None and row.folder_name is not None
        return {
            "status": "LISTED",
            "check_id": str(row.id),
            "folder": {
                "id": row.folder_id,
                "name": row.folder_name,
                "url": folder_url(row.folder_id),
            },
            "items": [ListedItem.of(data).shown() for data in row.items or []],
        }
    if row.status != "READY":
        return {
            "status": "FAILED",
            "error_code": row.error_code or "CHECK_INTERRUPTED",
        }
    assert row.folder_id is not None and row.folder_name is not None
    return {
        "status": "READY",
        "check_id": str(row.id),
        "folder": {
            "id": row.folder_id,
            "name": row.folder_name,
            "url": folder_url(row.folder_id),
        },
        "files": row.files or [],
    }


# --- pengambilan ---------------------------------------------------------------


def _item_states(
    db: Session, items: list[DriveTakeItemRow]
) -> dict[tuple[uuid.UUID, str], tuple[str, dict[str, Any] | None]]:
    """READY, DONE or SKIPPED per item, with the document saved from it."""
    linked = [i.document_id for i in items if i.document_id is not None]
    documents = {
        d.id: d
        for d in db.scalars(select(DocumentRow).where(DocumentRow.id.in_(linked)))
    }
    reviews: dict[uuid.UUID, tuple[int, str]] = {}
    for review in db.scalars(
        select(FormA5ReviewRow).where(FormA5ReviewRow.document_id.in_(linked))
    ):
        reviews[review.document_id] = (review.revision, review.status)
    for review in db.scalars(
        select(SpreadsheetReviewRow).where(SpreadsheetReviewRow.document_id.in_(linked))
    ):
        reviews[review.document_id] = (review.revision, review.status)
    states: dict[tuple[uuid.UUID, str], tuple[str, dict[str, Any] | None]] = {}
    for item in items:
        key = (item.take_id, item.drive_file_id)
        if item.skipped_at is not None:
            states[key] = ("SKIPPED", None)
            continue
        if item.document_id is None:
            states[key] = ("READY", None)
            continue
        document = documents[item.document_id]
        # A Form A5 uploaded before its review existed reads as revision 1.
        revision, status = reviews.get(document.id, (1, "REVIEW_REQUIRED"))
        done = (
            status == "CONFIRMED"
            or document.superseded_by_id is not None
            or document.removed_at is not None
        )
        states[key] = (
            "DONE" if done else "READY",
            {"id": str(document.id), "revision": revision},
        )
    return states


def _unfinished(
    items: list[DriveTakeItemRow],
    states: dict[tuple[uuid.UUID, str], tuple[str, dict[str, Any] | None]],
) -> bool:
    """As the review page counts it: a Rincian Penawaran is skipped with the
    Form A5 of its Vendor."""
    skipped_vendors = {
        vendor_key(i.vendor or "")
        for i in items
        if i.role == "FORM_A5" and states[(i.take_id, i.drive_file_id)][0] == "SKIPPED"
    }
    for item in items:
        state = states[(item.take_id, item.drive_file_id)][0]
        if state != "READY":
            continue
        if (
            item.role == "VENDOR_BID"
            and vendor_key(item.vendor or "") in skipped_vendors
        ):
            continue
        return True
    return False


def _items_of(db: Session, take_ids: list[uuid.UUID]) -> list[DriveTakeItemRow]:
    return list(
        db.scalars(
            select(DriveTakeItemRow)
            .where(DriveTakeItemRow.take_id.in_(take_ids))
            .order_by(DriveTakeItemRow.take_id, DriveTakeItemRow.position)
        )
    )


def take(
    db: Session, account: Account, check_id: uuid.UUID, oe_file_id: str | None
) -> uuid.UUID:
    """Takes the files the preview shows as taken into one review batch, and
    links the folder to the Pengadaan. All or nothing: one transaction."""
    check = db.get(DriveCheckRow, check_id)
    if check is None or check.procurement_id is None:
        raise DriveError("DRIVE_CHECK_NOT_FOUND", 404)
    # The Pengadaan first, so two pengambilan of it run one after another.
    procurement.require_procurement(db, check.procurement_id, lock=True)
    db.refresh(check, with_for_update=True)
    if check.status != "READY":
        raise DriveError("DRIVE_CHECK_NOT_READY", 409)
    if db.scalar(select(DriveTakeRow.id).where(DriveTakeRow.check_id == check.id)):
        raise DriveError("DRIVE_CHECK_TAKEN", 409)
    earlier = list(
        db.scalars(
            select(DriveTakeRow.id).where(
                DriveTakeRow.procurement_id == check.procurement_id
            )
        )
    )
    items = _items_of(db, earlier)
    if items:
        states = _item_states(db, items)
        for take_id in earlier:
            own = [i for i in items if i.take_id == take_id]
            if _unfinished(own, states):
                # One review batch at a time per Pengadaan.
                raise DriveError("DRIVE_BATCH_OPEN", 409)
    chosen = taken_files(check.files or [], oe_file_id)
    if not chosen:
        raise DriveError("NOTHING_TO_TAKE")
    # Coba lagi keeps a file again: the last bytes kept are the ones shown.
    stored = {
        row.drive_file_id: row
        for row in db.scalars(
            select(DriveFileRow)
            .where(DriveFileRow.check_id == check.id)
            .order_by(DriveFileRow.created_at)
        )
    }
    assert check.link is not None
    assert check.folder_id is not None and check.folder_name is not None
    row = DriveTakeRow(
        procurement_id=check.procurement_id,
        check_id=check.id,
        link=check.link,
        folder_id=check.folder_id,
        folder_name=check.folder_name,
        created_by_account_id=account.id,
        created_by_name=account.name,
    )
    db.add(row)
    db.flush()
    for position, entry in enumerate(chosen):
        kept = stored.get(entry.file["id"])
        if kept is None:
            raise DriveError("DRIVE_CHECK_NOT_READY", 409)
        db.add(
            DriveTakeItemRow(
                take_id=row.id,
                drive_file_id=entry.file["id"],
                position=position,
                role=entry.file["role"],
                vendor=None if entry.file["role"] == "OE" else entry.vendor,
                file_id=kept.id,
            )
        )
    link = db.get(DriveFolderLinkRow, check.procurement_id, with_for_update=True)
    if link is None:
        link = DriveFolderLinkRow(procurement_id=check.procurement_id)
        db.add(link)
    link.link = check.link
    link.folder_id = check.folder_id
    link.folder_name = check.folder_name
    link.last_take_id = row.id
    link.updated_at = datetime.now(UTC)
    db.flush()
    return row.id


def skip(db: Session, account: Account, take_id: uuid.UUID, drive_file_id: str) -> None:
    """ "Lewati dokumen" on a Form A5, or "Buang semua" on any document of a
    batch; saying it again changes nothing."""
    item = db.get(DriveTakeItemRow, (take_id, drive_file_id), with_for_update=True)
    if item is None:
        raise DriveError("DRIVE_ITEM_NOT_FOUND", 404)
    if item.skipped_at is not None:
        return
    state, _ = _item_states(db, [item])[(take_id, drive_file_id)]
    if state == "DONE":
        raise DriveError("DRIVE_ITEM_DONE", 409)
    item.skipped_at = datetime.now(UTC)
    item.skipped_by_account_id = account.id


def unlink(db: Session, procurement_id: uuid.UUID) -> None:
    """ "Ganti link": the Pengadaan forgets its folder; batches stay."""
    procurement.require_procurement(db, procurement_id)
    link = db.get(DriveFolderLinkRow, procurement_id, with_for_update=True)
    if link is not None:
        db.delete(link)


def attach_document(
    db: Session, procurement_id: uuid.UUID, document_id: uuid.UUID
) -> None:
    """Marks the batch file a new document was saved from: same Pengadaan,
    same role, same bytes, not saved or skipped yet, newest batch first."""
    document = db.get(DocumentRow, document_id)
    if document is None:
        return
    item = db.scalar(
        select(DriveTakeItemRow)
        .join(DriveTakeRow, DriveTakeRow.id == DriveTakeItemRow.take_id)
        .join(DriveFileRow, DriveFileRow.id == DriveTakeItemRow.file_id)
        .where(
            DriveTakeRow.procurement_id == procurement_id,
            DriveTakeItemRow.role == document.role,
            DriveTakeItemRow.document_id.is_(None),
            DriveTakeItemRow.skipped_at.is_(None),
            DriveFileRow.sha256 == document.sha256,
        )
        .order_by(DriveTakeRow.created_at.desc(), DriveTakeItemRow.position)
        .limit(1)
        .with_for_update(of=DriveTakeItemRow)
    )
    if item is not None:
        item.document_id = document_id
        db.flush()


def detach_document(db: Session, document_id: uuid.UUID) -> None:
    """A discarded upload leaves its batch file waiting again, as before it
    was saved."""
    db.execute(
        update(DriveTakeItemRow)
        .where(DriveTakeItemRow.document_id == document_id)
        .values(document_id=None)
    )


def overview(db: Session) -> dict[str, Any]:
    """Every linked folder and every review batch of the team."""
    takes = list(db.scalars(select(DriveTakeRow).order_by(DriveTakeRow.created_at)))
    items = _items_of(db, [t.id for t in takes])
    states = _item_states(db, items)
    checks = {
        c.id: c
        for c in db.scalars(
            select(DriveCheckRow).where(
                DriveCheckRow.id.in_([t.check_id for t in takes])
            )
        )
    }
    hashes = {
        file_id: sha256
        for file_id, sha256 in db.execute(
            select(DriveFileRow.id, DriveFileRow.sha256).where(
                DriveFileRow.id.in_([i.file_id for i in items])
            )
        )
    }
    batches = []
    for row in takes:
        files = {f["id"]: f for f in checks[row.check_id].files or []}
        batches.append(
            {
                "id": str(row.id),
                "procurement_id": str(row.procurement_id),
                "created_at": row.created_at.isoformat(),
                "folder": {
                    "id": row.folder_id,
                    "name": row.folder_name,
                    "url": folder_url(row.folder_id),
                },
                "items": [
                    {
                        "file": files[item.drive_file_id],
                        "vendor": item.vendor,
                        "sha256": hashes[item.file_id],
                        "status": states[(row.id, item.drive_file_id)][0],
                        "document": states[(row.id, item.drive_file_id)][1],
                    }
                    for item in items
                    if item.take_id == row.id
                ],
            }
        )
    by_id = {t.id: t for t in takes}
    links = []
    for link in db.scalars(select(DriveFolderLinkRow)):
        last = by_id[link.last_take_id]
        taken = [
            item.drive_file_id
            for item in items
            if by_id[item.take_id].procurement_id == link.procurement_id
            and by_id[item.take_id].folder_id == link.folder_id
        ]
        links.append(
            {
                "procurement_id": str(link.procurement_id),
                "link": link.link,
                "folder": {
                    "id": link.folder_id,
                    "name": link.folder_name,
                    "url": folder_url(link.folder_id),
                },
                "last_take": {"id": str(last.id), "at": last.created_at.isoformat()},
                "taken": list(dict.fromkeys(taken)),
            }
        )
    return {"links": links, "batches": batches}


def read_file(
    db: Session, files_store: OriginalFiles, file_id: uuid.UUID
) -> tuple[DriveFileRow, bytes]:
    """Kept bytes, checked against the size and hash recorded when kept."""
    row = db.get(DriveFileRow, file_id)
    if row is None:
        raise DriveError("RESOURCE_NOT_FOUND", 404)
    try:
        content = files_store.get(row.storage_key, row.byte_size)
    except StorageUnavailable as exc:
        raise DriveError("DOCUMENT_CONTENT_UNAVAILABLE", 409) from exc
    if (
        len(content) != row.byte_size
        or hashlib.sha256(content).hexdigest() != row.sha256
    ):
        raise DriveError("DOCUMENT_CONTENT_INTEGRITY_FAILED", 409)
    return row, content


def stored_for_upload(
    db: Session,
    files_store: OriginalFiles,
    procurement_id: uuid.UUID,
    file_id: uuid.UUID,
    sha256: str,
) -> tuple[str, bytes]:
    """The kept bytes of a folder file of this Pengadaan, when they are the
    bytes the browser read (same SHA-256). Returns the extension and bytes."""
    row, content = _kept_as_held(db, files_store, file_id, sha256)
    if row.procurement_id != procurement_id:
        raise DriveError("DRIVE_FILE_MISMATCH", 409)
    return row.extension, content


def stored_for_reading(
    db: Session, files_store: OriginalFiles, file_id: uuid.UUID, sha256: str
) -> tuple[str, bytes]:
    """The kept bytes of a folder file, when they are the bytes the browser
    holds (same SHA-256), for the spreadsheet reader. Any Akun may, as for
    the file's `source_url` (DEC-026). Returns the extension and bytes."""
    row, content = _kept_as_held(db, files_store, file_id, sha256)
    return row.extension, content


def _kept_as_held(
    db: Session, files_store: OriginalFiles, file_id: uuid.UUID, sha256: str
) -> tuple[DriveFileRow, bytes]:
    row, content = read_file(db, files_store, file_id)
    if row.sha256 != sha256.lower():
        raise DriveError("DRIVE_FILE_MISMATCH", 409)
    return row, content
