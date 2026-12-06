import logging
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.core.config import Settings
from app.core.database import Database
from app.core.document_owners import HEAOwnerDirectory
from app.core.errors import ErrorResponse
from app.core.hea_extraction import HEAExtractionService
from app.core.json_ingress import BoundedJSONCommands
from app.core.revisions import STALE_REVISION, RevisionConflict
from app.core.unexpected_errors import UnexpectedErrorBoundary
from app.modules.a5_intake.contracts import IntakeError
from app.modules.a5_intake.router import router as a5_intake_router
from app.modules.accounts.api.guard import SessionGuard
from app.modules.accounts.api.router import (
    SESSION_PATH,
    SIGN_IN_PATH,
    SIGN_OUT_PATH,
)
from app.modules.accounts.api.router import router as accounts_router
from app.modules.accounts.application.service import AccountService
from app.modules.activity.api.router import router as activity_router
from app.modules.bank_data_oe.api.folder_router import router as bank_folder_router
from app.modules.bank_data_oe.api.router import install_error_handler as bank_errors
from app.modules.bank_data_oe.api.router import router as bank_router
from app.modules.bank_data_oe.application.similar import TextEmbedder
from app.modules.bank_data_oe.infrastructure.embeddings import build_similar_search
from app.modules.documents.api.reading_router import router as reading_router
from app.modules.documents.api.router import router as documents_router
from app.modules.documents.api.spreadsheet_router import router as spreadsheet_router
from app.modules.documents.api.stored_router import router as stored_documents_router
from app.modules.documents.api.upload_router import router as upload_router
from app.modules.documents.application.ports import OriginalFiles
from app.modules.documents.application.service import DocumentService
from app.modules.documents.application.uploads import StoredUploads
from app.modules.documents.contracts import DocumentError
from app.modules.documents.infrastructure.memory import InMemoryDocumentRepository
from app.modules.documents.infrastructure.original_files import build_original_files
from app.modules.documents.infrastructure.storage import LocalSourceStorage
from app.modules.documents.infrastructure.validation import StructuralContentValidator
from app.modules.drive.api.router import router as drive_router
from app.modules.drive.application.checks import DriveChecks
from app.modules.drive.application.service import DriveError
from app.modules.drive.contracts import DriveClient
from app.modules.drive.infrastructure.google_client import build_drive_client
from app.modules.extraction.contracts import FormA5Provider, VendorNameFinder
from app.modules.extraction.infrastructure.readings import StoredReadings
from app.modules.extraction.selection import (
    build_extraction,
    build_spreadsheet_reader,
    select_vendor_finder,
)
from app.modules.extraction.structured import StructuredClient
from app.modules.hea.api.errors import install_error_handlers
from app.modules.hea.api.router import router as hea_router
from app.modules.hea.api.stored_router import router as stored_hea_router
from app.modules.hea.application.service import HEAService
from app.modules.hea.application.stored import HEAError
from app.modules.hea.contracts.diagnostics import DiagnosticFormA5Extractor
from app.modules.hea.infrastructure.local_extractor import LocalTextFormA5Extractor
from app.modules.hea.infrastructure.local_parser import PARSER_VERSION
from app.modules.hea.infrastructure.memory import InMemoryHEARepository
from app.modules.price_deviation.api.router import router as pd_router
from app.modules.price_deviation.api.stored_router import (
    router as stored_price_router,
)
from app.modules.price_deviation.application.models import PDError
from app.modules.price_deviation.application.service import PDService
from app.modules.price_deviation.application.stored import PriceResultError
from app.modules.price_deviation.infrastructure.matching import (
    ConservativeComponentMatcher,
)
from app.modules.price_deviation.infrastructure.memory import InMemoryPDRepository
from app.modules.price_deviation.infrastructure.xlsx_parser import (
    DeterministicWorkbookParser,
)
from app.modules.procurement.api.router import router as procurement_router
from app.modules.procurement.application.models import ProcurementError

API_PREFIX = "/api"
# create_app builds the Drive client from the settings unless one is given.
FROM_SETTINGS = object()


class HealthResponse(BaseModel):
    status: str
    database: str


def configure_logging(settings: Settings) -> None:
    logger = logging.getLogger("app")
    logger.setLevel(settings.log_level)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s [%(name)s] %(message)s"))
        logger.addHandler(handler)
    # SQL statements and bound parameters can carry bid amounts; keep them out.
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)


def create_app(
    settings: Settings | None = None,
    *,
    hea_service: HEAService | None = None,
    document_service: DocumentService | None = None,
    form_a5_extractor: DiagnosticFormA5Extractor | None = None,
    form_a5_provider: FormA5Provider | None = None,
    original_files: OriginalFiles | None = None,
    database: Database | None = None,
    account_service: AccountService | None = None,
    drive_client: DriveClient | None | object = FROM_SETTINGS,
    vendor_name_finder: VendorNameFinder | None | object = FROM_SETTINGS,
    spreadsheet_client: StructuredClient | None = None,
    text_embedder: TextEmbedder | None = None,
) -> FastAPI:
    settings = settings if settings is not None else Settings()
    configure_logging(settings)

    @asynccontextmanager
    async def lifespan(application):
        try:
            async with (
                application.state.stored_uploads.sweeping(),
                application.state.spreadsheet_readings.sweeping(),
            ):
                yield
        finally:
            await application.state.drive_checks.stop()
            application.state.document_service.close()
            application.state.database.dispose()

    application = FastAPI(
        title=settings.app_name,
        lifespan=lifespan,
        openapi_url=f"{API_PREFIX}/openapi.json" if settings.api_docs_enabled else None,
        docs_url=f"{API_PREFIX}/docs" if settings.api_docs_enabled else None,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
        responses={500: {"model": ErrorResponse}},
    )
    application.state.settings = settings
    application.state.database = database or Database(settings)
    application.state.account_service = account_service or AccountService(
        session_ttl=timedelta(hours=settings.session_ttl_hours),
        attempt_limit=settings.sign_in_attempt_limit,
        lockout=timedelta(minutes=settings.sign_in_lockout_minutes),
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

    local_reader = form_a5_extractor or LocalTextFormA5Extractor()
    application.state.hea_extraction_service = HEAExtractionService(
        application.state.document_service,
        application.state.hea_service,
        local_reader,
        PARSER_VERSION,
    )
    # Documents of real Pengadaan: PostgreSQL rows, permanent original files,
    # and one extraction seam whose provider the server settings choose.
    application.state.original_files = original_files or build_original_files(settings)
    application.state.form_a5_extraction = build_extraction(
        settings, local_reader, form_a5_provider
    )
    # Files sent in parts, kept until a step names them (data-contracts §23).
    application.state.stored_uploads = StoredUploads(
        application.state.database,
        application.state.original_files,
        unused_hours=settings.stored_upload_unused_hours,
        spreadsheet_bytes=settings.max_spreadsheet_bytes,
        pdf_bytes=settings.max_upload_bytes,
    )
    # OE and Rincian Penawaran read on the server; Gemini unless one is given.
    application.state.spreadsheet_readings = StoredReadings(
        application.state.database,
        unlinked_hours=settings.spreadsheet_unlinked_reading_hours,
    )
    application.state.spreadsheet_reader = build_spreadsheet_reader(
        settings, spreadsheet_client, application.state.spreadsheet_readings
    )

    # Acuan Mirip in Bantuan Estimasi: Gemini embeddings unless an embedder is
    # given; off without external providers (or without a Gemini key).
    application.state.similar_search = build_similar_search(
        settings, application.state.database, text_embedder
    )

    # Folder Pengadaan: read with the service account in the settings; without
    # a key every check fails at once and Drive is never called.
    application.state.drive_checks = DriveChecks(
        database=application.state.database,
        files=application.state.original_files,
        extraction=application.state.form_a5_extraction,
        client=build_drive_client(settings)
        if drive_client is FROM_SETTINGS
        else drive_client,  # pyright: ignore[reportArgumentType]
        vendor_finder=select_vendor_finder(settings)
        if vendor_name_finder is FROM_SETTINGS
        else vendor_name_finder,  # pyright: ignore[reportArgumentType]
        spreadsheet_reader=application.state.spreadsheet_reader,
        pdf_bytes=settings.max_upload_bytes,
        spreadsheet_bytes=settings.max_spreadsheet_bytes,
        check_seconds=settings.drive_check_seconds,
    )

    @application.exception_handler(DriveError)
    async def drive_error(request, exc):
        return JSONResponse(
            status_code=exc.status,
            content={
                "error": {
                    "code": exc.code,
                    "message": "The Folder Pengadaan command was rejected.",
                    "issues": [],
                }
            },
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

    @application.exception_handler(ProcurementError)
    async def procurement_error(request, exc):
        return JSONResponse(
            status_code=exc.status,
            content={
                "error": {
                    "code": exc.code,
                    "message": "The Pengadaan command was rejected.",
                    "issues": [
                        {"code": issue.code, "field": issue.field}
                        for issue in exc.issues
                    ],
                }
            },
        )

    @application.exception_handler(PriceResultError)
    async def price_result_error(request, exc):
        return JSONResponse(
            status_code=exc.status,
            content={
                "error": {
                    "code": exc.code,
                    "message": "The Harga Timpang request was rejected.",
                    "issues": [],
                }
            },
        )

    @application.exception_handler(HEAError)
    async def hea_error(request, exc):
        return JSONResponse(
            status_code=exc.status,
            content={
                "error": {
                    "code": exc.code,
                    "message": "The HEA command was rejected.",
                    "issues": []
                    if exc.field is None
                    else [{"code": exc.code, "field": exc.field}],
                }
            },
        )

    bank_errors(application)

    @application.exception_handler(RevisionConflict)
    async def revision_conflict(request, exc):
        return JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": STALE_REVISION,
                    "message": "The record has changed since it was read.",
                    "issues": [],
                }
            },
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

    application.include_router(accounts_router, prefix=API_PREFIX)
    application.include_router(procurement_router, prefix=API_PREFIX)
    application.include_router(activity_router, prefix=API_PREFIX)
    application.include_router(stored_documents_router, prefix=API_PREFIX)
    application.include_router(spreadsheet_router, prefix=API_PREFIX)
    application.include_router(reading_router, prefix=API_PREFIX)
    application.include_router(upload_router, prefix=API_PREFIX)
    application.include_router(stored_hea_router, prefix=API_PREFIX)
    application.include_router(drive_router, prefix=API_PREFIX)
    application.include_router(stored_price_router, prefix=API_PREFIX)
    application.include_router(bank_router, prefix=API_PREFIX)
    application.include_router(bank_folder_router, prefix=API_PREFIX)
    application.include_router(a5_intake_router, prefix=API_PREFIX)
    application.include_router(pd_router, prefix=API_PREFIX)
    application.add_middleware(BoundedJSONCommands)
    application.include_router(hea_router, prefix=API_PREFIX)
    application.include_router(documents_router, prefix=API_PREFIX)
    public = {
        ("POST", API_PREFIX + SIGN_IN_PATH),
        ("GET", API_PREFIX + SESSION_PATH),
        ("POST", API_PREFIX + SIGN_OUT_PATH),
        ("GET", f"{API_PREFIX}/health"),
    }
    if settings.api_docs_enabled:
        public |= {("GET", f"{API_PREFIX}/docs"), ("GET", f"{API_PREFIX}/openapi.json")}
    # Inside the error boundary, outside the JSON limits: a request without a
    # session is refused before its body is read.
    application.add_middleware(SessionGuard, public=public)
    application.add_middleware(UnexpectedErrorBoundary)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT"],
        allow_headers=["Content-Type", "X-Document-Filename"],
    )

    @application.get(
        f"{API_PREFIX}/health",
        response_model=HealthResponse,
        responses={503: {"model": HealthResponse}},
        tags=["health"],
    )
    def health(response: Response) -> HealthResponse:
        if application.state.database.is_available():
            return HealthResponse(status="ok", database="ok")
        response.status_code = 503
        return HealthResponse(status="unavailable", database="unavailable")

    return application
