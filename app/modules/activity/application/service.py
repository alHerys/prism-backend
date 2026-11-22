"""Recording and reading Aktivitas.

`record` runs inside the caller's transaction, so an entry exists exactly when
the command it describes was saved.
"""

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.accounts.application.models import Account

from ..infrastructure.tables import ActivityRow
from .models import Activity, ActivityModule, ActivityType, Actor


def _activity(row: ActivityRow) -> Activity:
    return Activity(
        id=row.id,
        created_at=row.created_at,
        procurement_id=row.procurement_id,
        module=row.module,  # pyright: ignore[reportArgumentType]
        type=row.type,
        summary=row.summary,
        snapshot_id=row.snapshot_id,
        actor=Actor(row.actor_account_id, row.actor_name),
    )


def record(
    db: Session,
    account: Account,
    *,
    module: ActivityModule,
    type: ActivityType,
    summary: str,
    procurement_id: uuid.UUID | None = None,
    snapshot_id: uuid.UUID | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Adds one entry; the actor always comes from the signed in Akun."""
    db.add(
        ActivityRow(
            procurement_id=procurement_id,
            module=module,
            type=type,
            summary=summary,
            snapshot_id=snapshot_id,
            actor_account_id=account.id,
            actor_name=account.name,
            details=details or {},
        )
    )
    db.flush()


def list_activities(
    db: Session, *, procurement_id: uuid.UUID | None = None
) -> list[Activity]:
    """Newest first, as the Dashboard and Riwayat show them."""
    query = select(ActivityRow).order_by(
        ActivityRow.created_at.desc(), ActivityRow.id.desc()
    )
    if procurement_id is not None:
        query = query.where(ActivityRow.procurement_id == procurement_id)
    return [_activity(row) for row in db.scalars(query)]


def mentions_document(
    db: Session, procurement_id: uuid.UUID, type: ActivityType, document_id: uuid.UUID
) -> bool:
    """Whether an entry of this kind names the document in its details."""
    return (
        db.scalar(
            select(ActivityRow.id)
            .where(
                ActivityRow.procurement_id == procurement_id,
                ActivityRow.type == type,
                ActivityRow.details["document_id"].astext == str(document_id),
            )
            .limit(1)
        )
        is not None
    )
