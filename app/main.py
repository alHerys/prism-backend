from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from app.core.config import Settings
from app.modules.hea.api.errors import install_error_handlers
from app.modules.hea.api.router import router as hea_router
from app.modules.hea.application.service import HEAService
from app.modules.hea.infrastructure.memory import InMemoryHEARepository


class HealthResponse(BaseModel):
    status: str


def create_app(
    settings: Settings | None = None, *, hea_service: HEAService | None = None
) -> FastAPI:
    settings = settings if settings is not None else Settings()
    application = FastAPI(title=settings.app_name)
    application.state.hea_service = (
        hea_service if hea_service is not None else HEAService(InMemoryHEARepository())
    )
    install_error_handlers(application)
    application.include_router(hea_router)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT"],
        allow_headers=["Content-Type"],
    )

    @application.get("/health", response_model=HealthResponse, tags=["health"])
    def health() -> HealthResponse:
        return HealthResponse(status="ok")

    return application
