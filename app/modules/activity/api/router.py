"""The team's Aktivitas, newest first (Dashboard and Riwayat)."""

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from app.core.database import SessionDep

from ..application.models import Activity
from ..application.service import list_activities

router = APIRouter(tags=["aktivitas"])


class ActorOut(BaseModel):
    account_id: str
    name: str


class ActivityOut(BaseModel):
    id: str
    created_at: str
    procurement_id: str | None
    module: Literal["PROCUREMENT", "HEA", "PRICE_DEVIATION", "BANK"]
    type: str
    summary: str
    snapshot_id: str | None
    actor: ActorOut


class ActivityList(BaseModel):
    items: list[ActivityOut]


def activity_json(activity: Activity) -> dict:
    return {
        "id": str(activity.id),
        "created_at": activity.created_at.isoformat(),
        "procurement_id": (
            str(activity.procurement_id) if activity.procurement_id else None
        ),
        "module": activity.module,
        "type": activity.type,
        "summary": activity.summary,
        "snapshot_id": str(activity.snapshot_id) if activity.snapshot_id else None,
        "actor": {
            "account_id": str(activity.actor.account_id),
            "name": activity.actor.name,
        },
    }


@router.get("/activities", response_model=ActivityList)
def activities(db: SessionDep) -> dict:
    return {"items": [activity_json(a) for a in list_activities(db)]}
