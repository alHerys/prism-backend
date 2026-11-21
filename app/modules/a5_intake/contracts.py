"""Unassigned extraction candidates. No vendor or financial approval is implied."""

import re
from decimal import Decimal
from typing import Annotated, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    value: Annotated[str, Field(max_length=48)] | None
    quote: Annotated[str, Field(max_length=500)] | None
    page: Annotated[int, Field(strict=True, ge=1, le=500)] | None

    @field_validator("value")
    @classmethod
    def finite_decimal(cls, value):
        if value is not None and not re.fullmatch(
            r"[0-9]{1,24}(?:\.[0-9]{1,12})?", value
        ):
            raise ValueError("Expected a nonnegative decimal string")
        return value


class A5Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    vendor_name: Annotated[str, Field(min_length=1, max_length=200)] | None
    vendor_quote: Annotated[str, Field(max_length=500)] | None
    hpb: Evidence
    hpj: Evidence
    knb: Evidence
    tkdn_barang: Evidence
    tkdn_jasa: Evidence

    @field_validator("vendor_name")
    @classmethod
    def meaningful_name(cls, value):
        if value is not None:
            value = value.strip()
            if not value or any(ord(char) < 32 for char in value):
                raise ValueError("Expected a vendor name")
        return value

    @field_validator("tkdn_barang", "tkdn_jasa")
    @classmethod
    def ratio(cls, evidence):
        if evidence.value is not None and Decimal(evidence.value) > 1:
            raise ValueError("Expected a ratio between zero and one")
        return evidence


class IntakeResult(BaseModel):
    sha256: str
    # The PRISM candidate (app.modules.extraction.contracts.FormA5Candidate).
    candidate: dict
    warnings: list[str]


class IntakeError(Exception):
    def __init__(self, code: str, status: int = 422):
        self.code = code
        self.status = status


class A5Intelligence(Protocol):
    def extract(self, content: bytes) -> A5Candidate: ...
