from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_ROOT = Path(__file__).resolve().parents[2]
# Stable Gemini Flash with PDF input (see app.modules.extraction.providers.gemini).
GEMINI_DEFAULT_MODEL = "gemini-3.8-flash"
# Gemini text embeddings for Acuan Mirip (DEC-031).
EMBEDDING_DEFAULT_MODEL = "gemini-embedding-001"
# Rows of one spreadsheet sheet that one request to the AI takes.
SPREADSHEET_PART_ROWS = 200


class Settings(BaseSettings):
    """Every runtime setting comes from the environment (or a local `.env`)."""

    model_config = SettingsConfigDict(
        env_prefix="PRISM_", env_file=".env", extra="ignore"
    )

    # Gemini, when it is the extraction provider. The older names GEMINI_API_KEY
    # and DOCUMENT_AI_MODEL still work. A blank model means the stable default.
    gemini_api_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("PRISM_GEMINI_API_KEY", "GEMINI_API_KEY"),
    )
    gemini_model: str = Field(
        default=GEMINI_DEFAULT_MODEL,
        validation_alias=AliasChoices("PRISM_GEMINI_MODEL", "DOCUMENT_AI_MODEL"),
    )
    # "low" | "medium" | "high"; blank leaves the model's default.
    gemini_thinking_level: str = "low"
    gemini_attempt_seconds: float = Field(default=25, gt=0)
    # The whole reading, retries included, before the local reader takes over.
    # The drop area of the frontend gives up after 60 seconds.
    gemini_deadline_seconds: float = Field(default=40, gt=0)
    gemini_max_attempts: int = Field(default=3, ge=1, le=5)
    gemini_concurrency: int = Field(default=4, ge=1)
    # OE and Rincian Penawaran read by Gemini on the server (DEC-029), only
    # when external providers are allowed. A model of their own. A sheet with
    # more rows than spreadsheet_part_rows is read in parts sent together.
    # Gemini writes about 165 tokens a second and a part about 7 a row, so a
    # part of 200 rows takes some 15 seconds: one attempt may take 60, one
    # request with its retries and its wait for a slot 90, and the whole
    # reading (every part and second try) 180.
    spreadsheet_model: str = GEMINI_DEFAULT_MODEL
    spreadsheet_thinking_level: str = "low"
    spreadsheet_part_rows: int = Field(default=SPREADSHEET_PART_ROWS, ge=1)
    spreadsheet_attempt_seconds: float = Field(default=60, gt=0)
    spreadsheet_request_seconds: float = Field(default=90, gt=0)
    spreadsheet_deadline_seconds: float = Field(default=180, gt=0)
    # Readings are kept so that the same file is read once. One that no
    # document, OE Historis or downloaded Drive file holds is deleted after this.
    spreadsheet_unlinked_reading_hours: float = Field(default=24, gt=0)
    # Acuan Mirip in Bantuan Estimasi (DEC-031): uraian found by meaning with
    # this Gemini embedding model, when external providers are allowed and a
    # Gemini key is set. Only references scoring at least similar_min_score
    # (cosine; provisional, changed only with Hery's approval) are taken.
    embedding_model: str = EMBEDDING_DEFAULT_MODEL
    similar_min_score: float = Field(default=0.75, ge=0, le=1)
    # One reading per PDF (SHA-256), kept in this process's memory.
    extraction_cache_entries: int = Field(default=256, ge=0)
    extraction_cache_seconds: float = Field(default=8 * 3600, gt=0)

    # Form A5 extraction: one seam, the provider chosen here. "local" reads the
    # PDF text layer on this server without AI. "novita" and "gemini" send the
    # document out and stay off unless external providers are allowed (DEC-021).
    extraction_provider: Literal["local", "novita", "gemini"] = "local"
    extraction_external_allowed: bool = False
    novita_url: str = ""
    novita_model: str = ""

    # Folder Pengadaan (DEC-025): the Google service account PRISM reads Drive
    # with, read-only. Hosting passes the key's JSON in
    # PRISM_DRIVE_SERVICE_ACCOUNT_JSON; locally PRISM_DRIVE_SERVICE_ACCOUNT_FILE
    # may name a key file outside the repo. Without a key, checks fail at once.
    drive_service_account_json: SecretStr = SecretStr("")
    drive_service_account_file: Path | None = None
    # The whole "Periksa folder", every file read included.
    drive_check_seconds: float = Field(default=600, gt=0)

    app_name: str = "PRISM API"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    cors_origins: list[str] = ["http://localhost:5173"]
    # A PDF; a spreadsheet (.xlsx, .xlsm, .xls) has its own, larger limit.
    max_upload_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    max_spreadsheet_bytes: int = Field(default=50 * 1024 * 1024, gt=0)
    # A file sent in parts is kept until no step has named it for this long;
    # the parts of one never finished go after as long since the last part.
    stored_upload_unused_hours: float = Field(default=24, gt=0)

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

    @field_validator("gemini_model", "spreadsheet_model")
    @classmethod
    def default_model_when_blank(cls, model: str) -> str:
        return model.strip() or GEMINI_DEFAULT_MODEL

    @field_validator("embedding_model")
    @classmethod
    def default_embedding_model_when_blank(cls, model: str) -> str:
        return model.strip() or EMBEDDING_DEFAULT_MODEL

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
