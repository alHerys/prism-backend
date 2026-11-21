from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PRISM_", env_file=".env", extra="ignore"
    )

    # Explicit aliases keep provider configuration outside frontend/runtime contracts.
    gemini_api_key: SecretStr = Field(
        default=SecretStr(""), validation_alias="GEMINI_API_KEY"
    )
    document_ai_model: str = Field(default="", validation_alias="DOCUMENT_AI_MODEL")

    app_name: str = "PRISM API"
    cors_origins: list[str] = ["http://localhost:5173"]
    max_upload_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    upload_root: Path = Path(__file__).resolve().parents[2] / ".runtime" / "uploads"

    @field_validator("cors_origins")
    @classmethod
    def require_explicit_origins(cls, origins: list[str]) -> list[str]:
        if any("*" in origin for origin in origins):
            raise ValueError("CORS origins must be explicit; wildcards are not allowed")
        return origins
