"""The Form A5 candidate every provider is translated into (data-contracts §5).

A candidate is never an approved figure: the Evaluator reviews and confirms it.
Each figure carries its evidence: a decimal string or null, the quote it was
read from, and the page. TKDN figures are ratios between zero and one.
"""

import re
from decimal import Decimal
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .structured import Usage

A5_FIGURES = ("hpb", "hpj", "knb", "tkdn_barang", "tkdn_jasa")
DECIMAL = re.compile(r"[0-9]{1,24}(?:\.[0-9]{1,12})?")


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    value: Annotated[str, Field(max_length=48)] | None
    quote: Annotated[str, Field(max_length=500)] | None
    page: Annotated[int, Field(strict=True, ge=1, le=500)] | None

    @field_validator("value")
    @classmethod
    def finite_decimal(cls, value):
        if value is not None and not DECIMAL.fullmatch(value):
            raise ValueError("Expected a nonnegative decimal string")
        return value


MISSING = Evidence(value=None, quote=None, page=None)


class CostLine(BaseModel):
    """One Barang or Jasa line of the Komponen Biaya table, as printed."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    name: Annotated[str, Field(min_length=1, max_length=200)]
    domestic: Evidence
    foreign: Evidence
    total: Evidence

    @field_validator("name")
    @classmethod
    def printable(cls, value: str) -> str:
        # Line breaks may come from a printed cell; other control characters not.
        if any(ord(c) < 32 and c not in "\n\r\t" for c in value):
            raise ValueError("Expected printable text")
        return value


class CostTotal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    domestic: Evidence
    foreign: Evidence
    total: Evidence


class PrintedCosts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    goods: CostTotal
    services: CostTotal
    combined: CostTotal
    offer_total: Evidence


class CostComponents(BaseModel):
    """Komponen Biaya read as printed; nothing in it is computed (DEC-023)."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    goods: list[CostLine] = Field(max_length=200)
    services: list[CostLine] = Field(max_length=200)
    printed: PrintedCosts


class FormA5Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    vendor_name: Annotated[str, Field(min_length=1, max_length=200)] | None
    vendor_quote: Annotated[str, Field(max_length=500)] | None
    hpb: Evidence
    hpj: Evidence
    knb: Evidence
    tkdn_barang: Evidence
    tkdn_jasa: Evidence
    # Absent or null when the provider did not read the table.
    komponen_biaya: CostComponents | None = None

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


def empty_candidate() -> FormA5Candidate:
    """Five blank figures: the Evaluator fills them from the document."""
    return FormA5Candidate(
        vendor_name=None,
        vendor_quote=None,
        **{field: MISSING for field in A5_FIGURES},
    )


class ProviderOutput(BaseModel):
    """What a provider hands back after translation into the PRISM contract."""

    model_config = ConfigDict(frozen=True)
    candidate: FormA5Candidate
    warnings: tuple[str, ...] = ()
    # Set when the candidate came from another provider than the one selected
    # (a fallback); the stored result names the provider that read it.
    provider: str | None = None


class ExtractionFailed(Exception):
    """A provider could not produce a candidate. `code` is safe to log and show;
    it never carries document content. `usage`: the tokens a reply cost when
    one came back but could not be used."""

    def __init__(self, code: str, usage: Usage | None = None):
        super().__init__(code)
        self.code = code
        self.usage = usage


class FormA5Provider(Protocol):
    """One way of reading Form A5. Selected by server settings, never by a request."""

    name: str

    async def extract(self, content: bytes) -> ProviderOutput: ...


class VendorNameFinder(Protocol):
    """Reads a Vendor's name out of a few lines of a Rincian Penawaran, or None.
    Selected by server settings, never by a request."""

    async def find_vendor(self, lines: list[str]) -> str | None: ...


class ExtractionResult(BaseModel):
    """The outcome stored with a document. A failed run still lets the upload stand;
    it has no candidate, and the Evaluator types the figures."""

    model_config = ConfigDict(frozen=True)
    provider: str
    status: Literal["EXTRACTED", "FAILED"]
    candidate: FormA5Candidate | None
    warnings: tuple[str, ...]
    failure_code: str | None = None
