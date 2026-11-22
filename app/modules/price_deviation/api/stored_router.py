"""Hasil Evaluasi Harga Timpang of a Pengadaan, kept in PostgreSQL.

Every route needs a session. The server calculates when an OE or Rincian
Penawaran is confirmed; these routes read the results and note a report.
Every amount is exact decimal text.
"""

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Response
from pydantic import BaseModel

from app.core.database import SessionDep
from app.core.errors import ErrorResponse
from app.modules.accounts.api.guard import CurrentAccount

from ..application import stored
from ..infrastructure.tables import PriceDeviationEvaluationRow

router = APIRouter(
    tags=["price-deviation"],
    responses={status: {"model": ErrorResponse} for status in (404, 422)},
)


class ActorOut(BaseModel):
    account_id: str
    name: str


class EvaluationOut(BaseModel):
    id: str
    procurement_id: str
    vendor_id: str
    vendor_name: str
    status: Literal["COMPLETE", "PARTIAL"]
    classified: int
    timpang: int
    unevaluated: int
    created_at: str
    created_by: ActorOut
    # Frozen copy: Pengadaan, Vendor, OE and Rincian Penawaran used, policy,
    # pairing rule, rows, totals, and the lines left out with their reason.
    snapshot: dict[str, Any]


class EvaluationList(BaseModel):
    items: list[EvaluationOut]


def evaluation_json(row: PriceDeviationEvaluationRow) -> dict:
    return {
        "id": str(row.id),
        "procurement_id": str(row.procurement_id),
        "vendor_id": str(row.vendor_id),
        "vendor_name": row.vendor_name,
        "status": row.status,
        "classified": row.classified,
        "timpang": row.timpang,
        "unevaluated": row.unevaluated,
        "created_at": row.created_at.isoformat(),
        "created_by": {
            "account_id": str(row.created_by_account_id),
            "name": row.created_by_name,
        },
        "snapshot": row.snapshot,
    }


EVALUATIONS = "/procurements/{procurement_id}/price-deviation/evaluations"


@router.get("/price-deviation/evaluations", response_model=EvaluationList)
def list_all_evaluations(db: SessionDep) -> dict:
    """Every Hasil Evaluasi Harga Timpang, newest first."""
    return {"items": [evaluation_json(r) for r in stored.list_evaluations(db)]}


@router.get(EVALUATIONS, response_model=EvaluationList)
def list_evaluations(procurement_id: uuid.UUID, db: SessionDep) -> dict:
    return {
        "items": [
            evaluation_json(r) for r in stored.list_evaluations(db, procurement_id)
        ]
    }


@router.get(EVALUATIONS + "/{evaluation_id}", response_model=EvaluationOut)
def read_evaluation(
    procurement_id: uuid.UUID, evaluation_id: uuid.UUID, db: SessionDep
) -> dict:
    return evaluation_json(stored.get_evaluation(db, procurement_id, evaluation_id))


@router.post(EVALUATIONS + "/{evaluation_id}/exports", status_code=204)
def record_export(
    procurement_id: uuid.UUID,
    evaluation_id: uuid.UUID,
    db: SessionDep,
    account: CurrentAccount,
) -> Response:
    """Notes that a report was made in the browser from this result."""
    stored.record_export(db, account, procurement_id, evaluation_id)
    return Response(status_code=204)
