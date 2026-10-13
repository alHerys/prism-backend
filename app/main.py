from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.core.config import Settings
from app.core.document_owners import HEAOwnerDirectory
from app.core.errors import ErrorResponse
from app.core.hea_extraction import HEAExtractionService
from app.core.json_ingress import BoundedJSONCommands
from app.core.unexpected_errors import UnexpectedErrorBoundary
from app.modules.a5_intake.contracts import A5Intelligence, IntakeError
from app.modules.a5_intake.gemini import GeminiA5Intelligence
from app.modules.a5_intake.router import router as a5_intake_router
from app.modules.documents.api.router import router as documents_router
from app.modules.documents.application.service import DocumentService
from app.modules.documents.contracts import DocumentError
from app.modules.documents.infrastructure.memory import InMemoryDocumentRepository
from app.modules.documents.infrastructure.storage import LocalSourceStorage
from app.modules.documents.infrastructure.validation import StructuralContentValidator
from app.modules.hea.api.errors import install_error_handlers
from app.modules.hea.api.router import router as hea_router
from app.modules.hea.application.service import HEAService
from app.modules.hea.contracts.diagnostics import DiagnosticFormA5Extractor
from app.modules.hea.infrastructure.local_extractor import LocalTextFormA5Extractor
from app.modules.hea.infrastructure.local_parser import PARSER_VERSION
from app.modules.hea.infrastructure.memory import InMemoryHEARepository
from app.modules.price_deviation.api.router import router as pd_router
from app.modules.price_deviation.application.models import PDError
from app.modules.price_deviation.application.service import PDService
from app.modules.price_deviation.infrastructure.matching import (
    ConservativeComponentMatcher,
)
from app.modules.price_deviation.infrastructure.memory import InMemoryPDRepository
from app.modules.price_deviation.infrastructure.xlsx_parser import (
    DeterministicWorkbookParser,
)


class HealthResponse(BaseModel):
    status: str


def create_app(
    settings: Settings | None = None,
    *,
    hea_service: HEAService | None = None,
    document_service: DocumentService | None = None,
    form_a5_extractor: DiagnosticFormA5Extractor | None = None,
    a5_intelligence: A5Intelligence | None = None,
) -> FastAPI:
    settings = settings if settings is not None else Settings()

    @asynccontextmanager
    async def lifespan(application):
        try:
            yield
        finally:
            application.state.document_service.close()

    application = FastAPI(
        title=settings.app_name,
        lifespan=lifespan,
        responses={500: {"model": ErrorResponse}},
    )
    application.state.hea_service = (
        hea_service if hea_service is not None else HEAService(InMemoryHEARepository())
    )
    install_error_handlers(application)
    application.state.document_service = document_service or DocumentService(
        HEAOwnerDirectory(application.state.hea_service),
        InMemoryDocumentRepository(),
        LocalSourceStorage(settings.upload_root),
        StructuralContentValidator(),
        max_upload_bytes=settings.max_upload_bytes,
    )

    application.state.hea_extraction_service = HEAExtractionService(
        application.state.document_service,
        application.state.hea_service,
        form_a5_extractor or LocalTextFormA5Extractor(),
        PARSER_VERSION,
    )

    @application.exception_handler(DocumentError)
    async def document_error(request, exc):
        return JSONResponse(
            status_code=exc.status,
            content={
                "error": {
                    "code": exc.code,
                    "message": "The document operation was rejected.",
                    "issues": [],
                }
            },
        )

    application.state.pd_service = PDService(
        InMemoryPDRepository(),
        application.state.document_service,
        HEAOwnerDirectory(application.state.hea_service),
        DeterministicWorkbookParser(),
        ConservativeComponentMatcher(),
    )

    @application.exception_handler(PDError)
    async def pd_error(request, exc):
        return JSONResponse(
            status_code=exc.status,
            content={
                "error": {
                    "code": exc.code,
                    "message": "The Price Deviation command was rejected.",
                    "issues": [
                        {"code": issue.code, "field": issue.field}
                        for issue in exc.issues
                    ],
                }
            },
        )

    application.state.a5_upload_limit = settings.max_upload_bytes
    application.state.a5_intelligence = a5_intelligence or GeminiA5Intelligence(
        settings.gemini_api_key.get_secret_value(), settings.document_ai_model
    )

    @application.exception_handler(IntakeError)
    async def intake_error(request, exc):
        return JSONResponse(
            status_code=exc.status,
            content={
                "error": {
                    "code": exc.code,
                    "message": "Form A5 extraction failed.",
                    "issues": [],
                }
            },
        )

    application.include_router(a5_intake_router)
    application.include_router(pd_router)
    application.add_middleware(BoundedJSONCommands)
    application.include_router(hea_router)
    application.include_router(documents_router)
    application.add_middleware(UnexpectedErrorBoundary)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT"],
        allow_headers=["Content-Type", "X-Document-Filename"],
    )

    @application.get("/health", response_model=HealthResponse, tags=["health"])
    def health() -> HealthResponse:
        return HealthResponse(status="ok")

    return application
