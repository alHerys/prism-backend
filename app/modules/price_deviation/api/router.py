"""Public reviewed workflow. All Decimal response values use string encoding."""

from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.core.errors import ErrorResponse

from ..application.models import EvaluationSnapshot, SessionRecord
from ..application.service import PDService
from ..contracts.commands import (
    ConfirmReview,
    CreateSession,
    Evaluate,
    SaveReview,
    SelectSources,
)
from ..domain.calculation import validate_component_values
from ..domain.models import Category, ValidationIssue


def safe_json(value):
    """Explicit recursive conversion, including raw candidate evidence quantities."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return {f.name: safe_json(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, dict):
        return {key: safe_json(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [safe_json(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class SourceAvailability:
    document_id: str
    storage_state: str


@dataclass(frozen=True, slots=True)
class UnpairedView:
    category: Category
    oe_component_ids: tuple[str, ...]
    bid_component_ids: tuple[str, ...]
    unpaired_oe_count: int
    unpaired_bid_count: int


@dataclass(frozen=True, slots=True)
class SessionView:
    record: SessionRecord
    source_availability: tuple[SourceAvailability, ...]
    unpaired: tuple[UnpairedView, ...]
    pair_validation: tuple[PairValidation, ...]


@dataclass(frozen=True, slots=True)
class PairValidation:
    pair_id: str
    validation_issues: tuple[ValidationIssue, ...]


def _service(request: Request):
    return request.app.state.pd_service


Service = Annotated[PDService, Depends(_service)]
router = APIRouter(
    prefix="/price-deviation/procurements/{p}/sessions",
    tags=["price-deviation"],
    responses={
        status: {"model": ErrorResponse} for status in (404, 409, 413, 422, 503)
    },
)


def view(service, record):
    # Session snapshot first, document annotation second: never invert lock order.
    availability = tuple(
        SourceAvailability(
            run.document_id,
            service.documents.get(record.procurement_id, run.document_id).storage_state,
        )
        for run in record.runs
    )
    unpaired = []
    if record.selection is not None:
        used = (
            {p.current.oe_component_id for p in record.pairs},
            {p.current.bid_component_id for p in record.pairs},
        )
        maps = service._components(record)
        for category in Category:
            oe, bid = tuple(
                tuple(
                    c.candidate_id
                    for c in mapping.values()
                    if c.category == category and c.candidate_id not in seen
                )
                for mapping, seen in zip(maps, used, strict=True)
            )
            unpaired.append(UnpairedView(category, oe, bid, len(oe), len(bid)))
    validation = tuple(
        PairValidation(
            pair.pair_id,
            validate_component_values(
                pair.current.oe_unit_price, pair.current.bid_unit_price
            ),
        )
        for pair in record.pairs
    )
    return SessionView(record, availability, tuple(unpaired), validation)


def response(service, record, status=200):
    return JSONResponse(status_code=status, content=safe_json(view(service, record)))


@router.post("", response_model=SessionView, status_code=201)
def create(p: UUID, command: CreateSession, service: Service):
    return response(service, service.create(str(p), command), 201)


@router.get("/{s}", response_model=SessionView)
def get(p: UUID, s: UUID, service: Service):
    return response(service, service.get(str(p), str(s)))


@router.put("/{s}/selection", response_model=SessionView)
def select(p: UUID, s: UUID, command: SelectSources, service: Service):
    return response(service, service.select(str(p), str(s), command))


@router.put("/{s}/review", response_model=SessionView)
def review(p: UUID, s: UUID, command: SaveReview, service: Service):
    return response(service, service.save_review(str(p), str(s), command))


@router.post("/{s}/confirm", response_model=SessionView)
def confirm(p: UUID, s: UUID, command: ConfirmReview, service: Service):
    return response(service, service.confirm(str(p), str(s), command))


@router.post("/{s}/evaluations", response_model=EvaluationSnapshot, status_code=201)
def evaluate(p: UUID, s: UUID, command: Evaluate, service: Service):
    result = service.evaluate(str(p), str(s), command.expected_revision)
    return JSONResponse(status_code=201, content=safe_json(result))


@router.get("/{s}/evaluations/{e}", response_model=EvaluationSnapshot)
def get_evaluation(p: UUID, s: UUID, e: UUID, service: Service):
    return JSONResponse(
        content=safe_json(service.get_evaluation(str(p), str(s), str(e)))
    )
