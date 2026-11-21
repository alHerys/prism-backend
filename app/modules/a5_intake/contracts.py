"""Unassigned extraction candidates. No vendor or financial approval is implied."""

from pydantic import BaseModel


class IntakeResult(BaseModel):
    sha256: str
    # The PRISM candidate (app.modules.extraction.contracts.FormA5Candidate).
    candidate: dict
    warnings: list[str]


class IntakeError(Exception):
    def __init__(self, code: str, status: int = 422):
        self.code = code
        self.status = status
