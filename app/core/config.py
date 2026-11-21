from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Every runtime setting comes from the environment (or a local `.env`)."""

    model_config = SettingsConfigDict(
        env_prefix="PRISM_", env_file=".env", extra="ignore"
    )

    # Explicit aliases keep provider configuration outside frontend/runtime contracts.
    gemini_api_key: SecretStr = Field(
        default=SecretStr(""), validation_alias="GEMINI_API_KEY"
    )
    document_ai_model: str = Field(default="", validation_alias="DOCUMENT_AI_MODEL")

    # Form A5 extraction: one seam, the provider chosen here. "local" reads the
    # PDF text layer on this server without AI. "novita" and "gemini" send the
    # document out and stay off unless external providers are allowed (DEC-021).
    extraction_provider: Literal["local", "novita", "gemini"] = "local"
    extraction_external_allowed: bool = False
    novita_url: str = ""
    novita_model: str = ""

    app_name: str = "PRISM API"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    cors_origins: list[str] = ["http://localhost:5173"]
    max_upload_bytes: int = Field(default=10 * 1024 * 1024, gt=0)

    # SQLAlchemy URL, e.g. postgresql+psycopg://user:password@host:5432/prism.
    # Kept secret because it carries the database password.
    database_url: SecretStr = SecretStr("")
    database_pool_size: int = Field(default=5, gt=0)
    database_connect_timeout_seconds: int = Field(default=5, gt=0)

    # Original files: a local folder during development, a bucket when hosted.
    storage_backend: Literal["local", "s3"] = "local"
    upload_root: Path = BACKEND_ROOT / ".runtime" / "uploads"
    s3_bucket: str = ""
    s3_prefix: str = ""
    s3_endpoint_url: str = ""
    s3_region: str = ""

    # Session cookie. Secure stays on unless explicitly disabled for plain-HTTP
    # local development.
    session_cookie_name: str = "prism_session"
    session_cookie_secure: bool = True
    session_cookie_samesite: Literal["lax", "strict"] = "lax"
    session_ttl_hours: int = Field(default=8, gt=0)
    # Failed sign ins on one identifier before it is locked, and for how long.
    sign_in_attempt_limit: int = Field(default=5, gt=0)
    sign_in_lockout_minutes: int = Field(default=15, gt=0)

    # /api/docs and /api/openapi.json, open without a session. Development only.
    api_docs_enabled: bool = False

    @field_validator("cors_origins")
    @classmethod
    def require_explicit_origins(cls, origins: list[str]) -> list[str]:
        if any("*" in origin for origin in origins):
            raise ValueError("CORS origins must be explicit; wildcards are not allowed")
        return origins

    @field_validator("database_url")
    @classmethod
    def require_postgresql(cls, url: SecretStr) -> SecretStr:
        value = url.get_secret_value()
        # Hosting providers hand out postgres:// or postgresql:// URLs.
        for scheme in ("postgres://", "postgresql://"):
            if value.startswith(scheme):
                value = "postgresql+psycopg://" + value.removeprefix(scheme)
        if value and not value.startswith("postgresql+psycopg://"):
            raise ValueError("database_url must be a PostgreSQL URL")
        return SecretStr(value)

    @model_validator(mode="after")
    def require_bucket_for_s3(self) -> Settings:
        if self.storage_backend == "s3" and not self.s3_bucket:
            raise ValueError("s3_bucket is required when storage_backend is s3")
        return self
