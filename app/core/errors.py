"""Safe HTTP error schemas reused across application features."""

from pydantic import BaseModel, ConfigDict


class ErrorIssue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    code: str
    field: str


class ErrorDetail(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    code: str
    message: str
    issues: tuple[ErrorIssue, ...]


class ErrorResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    error: ErrorDetail
