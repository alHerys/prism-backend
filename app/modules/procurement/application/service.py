"""Creating Pengadaan, adding Vendor, and reading them back.

Every Akun sees and works on every Pengadaan (DEC-026). Each command records
its Aktivitas in the same transaction, with the actor from the session.
"""

import re
import uuid
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.revisions import require_revision
from app.modules.accounts.application.models import Account
from app.modules.activity.application import service as activity

from ..domain.models import PROCUREMENT_CATEGORIES, match_fungsi, vendor_name_key
from ..infrastructure.tables import ProcurementRow, VendorRow
from .models import (
    NewProcurement,
    Procurement,
    ProcurementDetail,
    ProcurementError,
    ProcurementIssue,
    Vendor,
)


def _vendor(row: VendorRow) -> Vendor:
    return Vendor(row.id, row.procurement_id, row.name, row.created_at)


def _procurement(row: ProcurementRow, vendors: list[VendorRow]) -> Procurement:
    return Procurement(
        id=row.id,
        name=row.name,
        number=row.number,
        function_name=row.function_name,
        category=row.category,
        revision=row.revision,
        created_at=row.created_at,
        vendors=tuple(_vendor(v) for v in vendors),
    )


def _required(**fields: str) -> None:
    missing = tuple(
        ProcurementIssue("REQUIRED", name)
        for name, value in fields.items()
        if not value
    )
    if missing:
        raise ProcurementError("FIELD_REQUIRED", missing)


def _vendors_of(db: Session, procurement_ids: list[uuid.UUID]) -> dict:
    grouped: dict[uuid.UUID, list[VendorRow]] = defaultdict(list)
    if not procurement_ids:
        return grouped
    rows = db.scalars(
        select(VendorRow)
        .where(VendorRow.procurement_id.in_(procurement_ids))
        .order_by(VendorRow.created_at, VendorRow.id)
    )
    for row in rows:
        grouped[row.procurement_id].append(row)
    return grouped


_WIB = ZoneInfo("Asia/Jakarta")
# Another Akun may take the same number between reading and saving it.
_NUMBER_ATTEMPTS = 5


def numbering_year(now: datetime | None = None) -> int:
    """The year of the number: the calendar year in WIB, whatever zone `now` is in."""
    return (now or datetime.now(_WIB)).astimezone(_WIB).year


def _next_number(db: Session, year: int) -> str:
    """PRC-<year>-<running number>, one more than the highest of that year.

    The running number has three digits and grows to four after 999. Numbers that
    were typed in another format are left alone and never counted.
    """
    prefix = f"PRC-{year}-"
    pattern = re.compile(rf"{prefix}(\d+)")
    highest = 0
    for existing in db.scalars(
        select(ProcurementRow.number).where(ProcurementRow.number.like(f"{prefix}%"))
    ):
        found = pattern.fullmatch(existing)
        if found:
            highest = max(highest, int(found.group(1)))
    return f"{prefix}{highest + 1:03d}"


def create_procurement(
    db: Session,
    account: Account,
    new: NewProcurement,
    *,
    now: datetime | None = None,
) -> Procurement:
    name = new.name.strip()
    _required(name=name)
    function_name = match_fungsi(new.function_name)
    if function_name is None:
        raise ProcurementError(
            "FUNGSI_UNKNOWN", (ProcurementIssue("UNKNOWN", "function_name"),)
        )
    if new.category not in PROCUREMENT_CATEGORIES:
        raise ProcurementError(
            "CATEGORY_REQUIRED", (ProcurementIssue("REQUIRED", "category"),)
        )
    year = numbering_year(now)
    for _ in range(_NUMBER_ATTEMPTS):
        row = ProcurementRow(
            name=name,
            number=_next_number(db, year),
            function_name=function_name,
            category=new.category,
            revision=1,
        )
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
            break
        except IntegrityError:
            # Another Akun saved the same number at the same moment: take the next one.
            continue
    else:
        raise ProcurementError("DUPLICATE_NUMBER")
    activity.record(
        db,
        account,
        module="PROCUREMENT",
        type="CREATED",
        summary=f"Pengadaan {name} dibuat",
        procurement_id=row.id,
    )
    db.refresh(row)
    return _procurement(row, [])


def list_procurements(db: Session) -> list[Procurement]:
    """Newest first, each with its Vendor."""
    rows = list(
        db.scalars(
            select(ProcurementRow).order_by(
                ProcurementRow.created_at.desc(), ProcurementRow.id.desc()
            )
        )
    )
    vendors = _vendors_of(db, [row.id for row in rows])
    return [_procurement(row, vendors[row.id]) for row in rows]


def get_procurement(db: Session, procurement_id: uuid.UUID) -> ProcurementDetail:
    row = db.get(ProcurementRow, procurement_id)
    if row is None:
        raise ProcurementError("PROCUREMENT_NOT_FOUND")
    vendors = _vendors_of(db, [row.id])[row.id]
    return ProcurementDetail(
        procurement=_procurement(row, vendors),
        activities=tuple(activity.list_activities(db, procurement_id=row.id)),
    )


def add_vendor(
    db: Session,
    account: Account,
    procurement_id: uuid.UUID,
    name: str,
    *,
    expected_revision: int | None = None,
) -> tuple[Vendor, int]:
    """Returns the Vendor and the Pengadaan revision after it was added."""
    # The row lock puts Vendor additions to one Pengadaan one after another.
    row = db.get(ProcurementRow, procurement_id, with_for_update=True)
    if row is None:
        raise ProcurementError("PROCUREMENT_NOT_FOUND")
    require_revision(row.revision, expected_revision)
    name = name.strip()
    _required(name=name)
    key = vendor_name_key(name)
    taken = db.scalar(
        select(VendorRow.id).where(
            VendorRow.procurement_id == row.id, VendorRow.name_key == key
        )
    )
    if taken:
        raise ProcurementError("DUPLICATE_VENDOR")
    vendor = VendorRow(procurement_id=row.id, name=name, name_key=key)
    db.add(vendor)
    row.revision += 1
    db.flush()
    activity.record(
        db,
        account,
        module="PROCUREMENT",
        type="VENDOR_ADDED",
        summary=f"Vendor {name} ditambahkan",
        procurement_id=row.id,
        details={"vendor_id": str(vendor.id)},
    )
    db.refresh(vendor)
    return _vendor(vendor), row.revision


def require_procurement(
    db: Session, procurement_id: uuid.UUID, *, lock: bool = False
) -> None:
    """With `lock`, the Pengadaan row stays locked until the transaction ends;
    commands that recalculate HEA take it first, as the calculation does."""
    if db.get(ProcurementRow, procurement_id, with_for_update=lock) is None:
        raise ProcurementError("PROCUREMENT_NOT_FOUND")


def lock_vendor(db: Session, procurement_id: uuid.UUID, vendor_id: uuid.UUID) -> Vendor:
    """The Vendor of this Pengadaan, locked until the transaction ends, so
    commands on one Vendor's documents run one after another."""
    require_procurement(db, procurement_id)
    row = db.get(VendorRow, vendor_id, with_for_update=True)
    if row is None or row.procurement_id != procurement_id:
        raise ProcurementError("VENDOR_NOT_FOUND")
    return _vendor(row)
