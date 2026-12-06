"""Preferensi and Hasil Evaluasi HEA of a Pengadaan, kept in PostgreSQL.

Every route needs a session. Percentages are ratios 0–1 and every figure is
decimal text. The calculation runs on the server with `Decimal`; the actor of
each command comes from the session.
"""

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Response
from pydantic import BaseModel, ConfigDict, Field

from app.core.database import SessionDep
from app.core.errors import ErrorResponse
from app.modules.accounts.api.guard import CurrentAccount

from ..application import stored
from ..application.stored import Evaluation, Preferences, SelectedDocument

router = APIRouter(
    tags=["hea"],
    responses={status: {"model": ErrorResponse} for status in (404, 409, 422)},
)


class ActorOut(BaseModel):
    account_id: str
    name: str


class PreferencesOut(BaseModel):
    """Revision 0 and null values while nothing was typed (no defaults)."""

    procurement_id: str
    revision: int
    preferensi_barang: str | None
    preferensi_jasa: str | None
    confirmed: bool
    updated_at: str | None
    updated_by: ActorOut | None
    confirmed_at: str | None
    confirmed_by: ActorOut | None


class PreferencesList(BaseModel):
    items: list[PreferencesOut]


class SavePreferencesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0)
    preferensi_barang: str = Field(max_length=80)
    preferensi_jasa: str = Field(max_length=80)


class ConfirmPreferencesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0)


class SelectedDocumentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: uuid.UUID
    expected_revision: int = Field(ge=1)


class EvaluateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_preferences_revision: int = Field(ge=0)
    documents: Annotated[list[SelectedDocumentIn], Field(max_length=500)]


class ResultOut(BaseModel):
    """One ranked Vendor at full precision; `hea_display` is whole rupiah
    (ROUND_HALF_UP). Equal HEA share a rank and are `tied`."""

    vendor_id: str
    vendor_name: str
    document_id: str
    document_revision: int
    rank: int
    tied: bool
    hpb: str
    hpj: str
    knb: str
    tkdn_barang: str
    tkdn_jasa: str
    total: str
    tkdn_gabungan: str | None
    kp_barang: str
    kp_jasa: str
    he_barang: str
    he_jasa: str
    he_gabungan: str
    hea: str
    hea_display: str


class EvaluationOut(BaseModel):
    id: str
    procurement_id: str
    status: Literal["COMPLETE", "PARTIAL"]
    created_at: str
    created_by: ActorOut
    results: list[ResultOut]
    # Frozen copy: procurement, Preferensi, policy, the reviewed Form A5 used,
    # Vendors left out, and the results as calculated.
    snapshot: dict[str, Any]


class EvaluationList(BaseModel):
    items: list[EvaluationOut]


def _actor(actor) -> dict | None:
    if actor is None:
        return None
    return {"account_id": str(actor.account_id), "name": actor.name}


def preferences_json(p: Preferences) -> dict:
    return {
        "procurement_id": str(p.procurement_id),
        "revision": p.revision,
        "preferensi_barang": None
        if p.preferensi_barang is None
        else stored.text(p.preferensi_barang),
        "preferensi_jasa": None
        if p.preferensi_jasa is None
        else stored.text(p.preferensi_jasa),
        "confirmed": p.confirmed,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
        "updated_by": _actor(p.updated_by),
        "confirmed_at": p.confirmed_at.isoformat() if p.confirmed_at else None,
        "confirmed_by": _actor(p.confirmed_by),
    }


def evaluation_json(e: Evaluation) -> dict:
    return {
        "id": str(e.id),
        "procurement_id": str(e.procurement_id),
        "status": e.status,
        "created_at": e.created_at.isoformat(),
        "created_by": _actor(e.created_by),
        "results": stored.result_records(e),
        "snapshot": e.snapshot,
    }


PREFERENCES = "/procurements/{procurement_id}/hea/preferences"
EVALUATIONS = "/procurements/{procurement_id}/hea/evaluations"


@router.get("/hea/preferences", response_model=PreferencesList)
def list_preferences(db: SessionDep) -> dict:
    return {"items": [preferences_json(p) for p in stored.list_preferences(db)]}


@router.get(PREFERENCES, response_model=PreferencesOut)
def read_preferences(procurement_id: uuid.UUID, db: SessionDep) -> dict:
    return preferences_json(stored.get_preferences(db, procurement_id))


@router.put(PREFERENCES, response_model=PreferencesOut)
def save_preferences(
    procurement_id: uuid.UUID,
    body: SavePreferencesIn,
    db: SessionDep,
    account: CurrentAccount,
) -> dict:
    """Other values raise the revision and need a new confirmation; the same
    values change nothing."""
    return preferences_json(
        stored.save_preferences(
            db,
            account,
            procurement_id,
            expected_revision=body.expected_revision,
            preferensi_barang=body.preferensi_barang,
            preferensi_jasa=body.preferensi_jasa,
        )
    )


@router.post(PREFERENCES + "/confirmation", response_model=PreferencesOut)
def confirm_preferences(
    procurement_id: uuid.UUID,
    body: ConfirmPreferencesIn,
    db: SessionDep,
    account: CurrentAccount,
) -> dict:
    return preferences_json(
        stored.confirm_preferences(
            db, account, procurement_id, expected_revision=body.expected_revision
        )
    )


@router.get("/hea/evaluations", response_model=EvaluationList)
def list_all_evaluations(db: SessionDep) -> dict:
    """Every Hasil Evaluasi HEA, newest first."""
    return {"items": [evaluation_json(e) for e in stored.list_evaluations(db)]}


@router.get(EVALUATIONS, response_model=EvaluationList)
def list_evaluations(procurement_id: uuid.UUID, db: SessionDep) -> dict:
    return {
        "items": [
            evaluation_json(e) for e in stored.list_evaluations(db, procurement_id)
        ]
    }


@router.post(
    EVALUATIONS,
    response_model=EvaluationOut,
    status_code=201,
    responses={200: {"model": EvaluationOut}},
)
def evaluate(
    procurement_id: uuid.UUID,
    body: EvaluateIn,
    db: SessionDep,
    account: CurrentAccount,
    response: Response,
) -> dict:
    """Calculates HEA from the named confirmed Form A5 with the confirmed
    Preferensi. 201 with a new Hasil Evaluasi; 200 with the latest one when
    the inputs are the same as its inputs."""
    evaluation, created = stored.evaluate(
        db,
        account,
        procurement_id,
        expected_preferences_revision=body.expected_preferences_revision,
        documents=[
            SelectedDocument(d.document_id, d.expected_revision) for d in body.documents
        ],
    )
    if not created:
        response.status_code = 200
    return evaluation_json(evaluation)


@router.get(EVALUATIONS + "/{evaluation_id}", response_model=EvaluationOut)
def read_evaluation(
    procurement_id: uuid.UUID, evaluation_id: uuid.UUID, db: SessionDep
) -> dict:
    return evaluation_json(stored.get_evaluation(db, procurement_id, evaluation_id))


class ExportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: stored.ExportKind = "EXCEL"


@router.post(EVALUATIONS + "/{evaluation_id}/exports", status_code=204)
def record_export(
    procurement_id: uuid.UUID,
    evaluation_id: uuid.UUID,
    db: SessionDep,
    account: CurrentAccount,
    body: ExportIn | None = None,
) -> Response:
    """Notes that a file was made in the browser from this result: the Excel
    report (default, also without a body) or the Berita Acara."""
    kind = (body or ExportIn()).kind
    stored.record_export(db, account, procurement_id, evaluation_id, kind)
    return Response(status_code=204)
