"""Pengadaan and Vendor: create, list, read one, add a Vendor."""

import uuid
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from app.core.database import SessionDep
from app.core.errors import ErrorResponse
from app.modules.accounts.api.guard import CurrentAccount
from app.modules.activity.api.router import ActivityOut, activity_json
from app.modules.bank_data_oe.application import workspace as oe_workspace
from app.modules.hea.application import stored as hea

from ..application import service
from ..application.models import NewProcurement, Procurement, Vendor

router = APIRouter(
    tags=["pengadaan"],
    responses={
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)


class CreateProcurementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=300)
    function_name: str = Field(max_length=200)
    # Checked by the service, so a missing Kategori gets its own error code.
    category: str | None = Field(default=None, max_length=32)


class AddVendorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=300)
    expected_revision: int | None = Field(
        default=None,
        ge=1,
        description="The Pengadaan revision the page was based on; refused with "
        "STALE_REVISION when it has changed since.",
    )


class VendorOut(BaseModel):
    id: str
    procurement_id: str
    name: str
    created_at: str


class ProcurementOut(BaseModel):
    id: str
    name: str
    number: str
    function_name: str
    category: Literal["Barang", "Jasa", "Barang/Jasa"]
    revision: int
    created_at: str
    vendors: list[VendorOut]
    # OE Workspace: none (Belum ada), draft (Draft), done (Selesai) or
    # uploaded (Diunggah).
    oe_status: Literal["none", "draft", "done", "uploaded"]


class ProcurementList(BaseModel):
    items: list[ProcurementOut]


class ProcurementDetailOut(ProcurementOut):
    activities: list[ActivityOut]


class AddedVendorOut(VendorOut):
    procurement_revision: int


def vendor_json(vendor: Vendor) -> dict:
    return {
        "id": str(vendor.id),
        "procurement_id": str(vendor.procurement_id),
        "name": vendor.name,
        "created_at": vendor.created_at.isoformat(),
    }


def procurement_json(procurement: Procurement, oe_status: str = "none") -> dict:
    return {
        "id": str(procurement.id),
        "name": procurement.name,
        "number": procurement.number,
        "function_name": procurement.function_name,
        "category": procurement.category,
        "revision": procurement.revision,
        "created_at": procurement.created_at.isoformat(),
        "vendors": [vendor_json(v) for v in procurement.vendors],
        "oe_status": oe_status,
    }


@router.post("/procurements", status_code=201, response_model=ProcurementOut)
def create_procurement(
    body: CreateProcurementRequest, db: SessionDep, account: CurrentAccount
) -> dict:
    created = service.create_procurement(
        db,
        account,
        NewProcurement(body.name, body.function_name, body.category),
    )
    return procurement_json(created)


@router.get("/procurements", response_model=ProcurementList)
def list_procurements(db: SessionDep) -> dict:
    found = service.list_procurements(db)
    statuses = oe_workspace.oe_statuses(db, [p.id for p in found])
    return {"items": [procurement_json(p, statuses[p.id]) for p in found]}


@router.get("/procurements/{procurement_id}", response_model=ProcurementDetailOut)
def get_procurement(procurement_id: uuid.UUID, db: SessionDep) -> dict:
    detail = service.get_procurement(db, procurement_id)
    statuses = oe_workspace.oe_statuses(db, [procurement_id])
    return {
        **procurement_json(detail.procurement, statuses[procurement_id]),
        "activities": [activity_json(a) for a in detail.activities],
    }


@router.post(
    "/procurements/{procurement_id}/vendors",
    status_code=201,
    response_model=AddedVendorOut,
)
def add_vendor(
    procurement_id: uuid.UUID,
    body: AddVendorRequest,
    db: SessionDep,
    account: CurrentAccount,
) -> dict:
    """A new Vendor brings the Hasil Evaluasi HEA up to date: without a Form A5
    it is left out of the ranking."""
    vendor, revision = service.add_vendor(
        db,
        account,
        procurement_id,
        body.name,
        expected_revision=body.expected_revision,
    )
    hea.recalculate(db, account, procurement_id)
    return {**vendor_json(vendor), "procurement_revision": revision}
