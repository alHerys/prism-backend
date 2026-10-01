import asyncio
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request

from app.modules.documents.contracts import DocumentError

from ..application.models import (
    EvaluationSnapshot,
    PreferenceRecord,
    Procurement,
    ProcurementOverview,
    ReviewRecord,
    Vendor,
)
from ..application.service import HEAService
from ..contracts.commands import (
    ConfirmPreferencesCommand,
    ConfirmReviewCommand,
    CreateNamedResource,
    EvaluateCommand,
    SavePreferencesCommand,
    SaveReviewCommand,
)
from ..contracts.extraction import ContractModel
from ..domain import ValidationIssue
from .errors import ErrorResponse


class ReviewResponse(ContractModel):
    record: ReviewRecord
    validation_issues: tuple[ValidationIssue, ...]


def _service(request: Request) -> HEAService:
    return request.app.state.hea_service


Service = Annotated[HEAService, Depends(_service)]
router = APIRouter(
    prefix="/hea",
    tags=["hea"],
    responses={status: {"model": ErrorResponse} for status in (404, 409, 422)},
)


def _view(service: HEAService, record: ReviewRecord) -> ReviewResponse:
    return ReviewResponse(
        record=record, validation_issues=service.review_value_issues(record)
    )


@router.post("/procurements", response_model=Procurement, status_code=201)
def create_procurement(command: CreateNamedResource, service: Service):
    return service.create_procurement(command.name)


@router.post("/procurements/{p}/vendors", response_model=Vendor, status_code=201)
def create_vendor(p: UUID, command: CreateNamedResource, service: Service):
    return service.create_vendor(str(p), command.name)


@router.get("/procurements/{p}", response_model=ProcurementOverview)
def get_procurement(p: UUID, service: Service):
    return service.get_procurement(str(p))


@router.get("/procurements/{p}/documents/{d}/review", response_model=ReviewResponse)
def get_review(p: UUID, d: UUID, service: Service):
    return _view(service, service.get_review(str(p), str(d)))


@router.put("/procurements/{p}/documents/{d}/review", response_model=ReviewResponse)
def save_review(p: UUID, d: UUID, command: SaveReviewCommand, service: Service):
    return _view(
        service,
        service.save_review(str(p), str(d), command.expected_revision, command.values),
    )


@router.post("/procurements/{p}/documents/{d}/confirm", response_model=ReviewResponse)
def confirm_review(p: UUID, d: UUID, command: ConfirmReviewCommand, service: Service):
    return _view(
        service,
        service.confirm_review(
            str(p), str(d), command.expected_revision, command.verified_issue_ids
        ),
    )


@router.put("/procurements/{p}/preferences", response_model=PreferenceRecord)
def save_preferences(p: UUID, command: SavePreferencesCommand, service: Service):
    return service.save_preferences(str(p), command.expected_revision, command.values)


@router.post("/procurements/{p}/preferences/confirm", response_model=PreferenceRecord)
def confirm_preferences(p: UUID, command: ConfirmPreferencesCommand, service: Service):
    return service.confirm_preferences(str(p), command.expected_revision)


@router.post(
    "/procurements/{p}/evaluations", response_model=EvaluationSnapshot, status_code=201
)
def evaluate(p: UUID, command: EvaluateCommand, service: Service):
    return service.evaluate(str(p), command)


@router.get("/procurements/{p}/evaluations/{e}", response_model=EvaluationSnapshot)
def get_evaluation(p: UUID, e: UUID, service: Service):
    return service.get_evaluation(str(p), str(e))


@router.post(
    "/procurements/{p}/documents/{d}/extract",
    response_model=ReviewResponse,
    status_code=201,
    responses={503: {"model": ErrorResponse}},
)
async def extract_document(p: UUID, d: UUID, request: Request, service: Service):
    async for chunk in request.stream():
        if chunk:
            raise DocumentError("EXTRACTION_BODY_MUST_BE_EMPTY", 422)
    operation = asyncio.create_task(
        request.app.state.hea_extraction_service.extract(str(p), str(d))
    )

    stopping = asyncio.Event()

    async def disconnected():
        while not stopping.is_set():
            if await request.is_disconnected():
                raise asyncio.CancelledError
            await asyncio.sleep(0.05)

    watcher = asyncio.create_task(disconnected())
    try:
        done, _ = await asyncio.wait(
            (operation, watcher), return_when=asyncio.FIRST_COMPLETED
        )
        if watcher in done:
            raise asyncio.CancelledError
        return _view(service, await operation)
    finally:
        stopping.set()
        for task in (operation, watcher):
            if not task.done():
                task.cancel()
        await asyncio.gather(operation, watcher, return_exceptions=True)
