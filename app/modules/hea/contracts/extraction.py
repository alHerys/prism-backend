"""Extraction is candidate data, even when all fields are readable."""

import re
from decimal import Decimal, DecimalException
from enum import StrEnum
from typing import Annotated, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictStr,
    StringConstraints,
    model_validator,
)


def _decimal_string(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Decimal values must be strings")
    if not re.fullmatch(
        r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value
    ):
        raise ValueError("Expected a finite decimal string without separators")
    try:
        finite = Decimal(value).is_finite()
    except DecimalException as exc:
        raise ValueError("Expected a finite decimal string") from exc
    if not finite:
        raise ValueError("Expected a finite decimal string")
    return value


DecimalString = Annotated[str, BeforeValidator(_decimal_string)]
Identity = Annotated[str, StringConstraints(strict=True, pattern=r"\S")]
A5_FIELDS = ("hpb", "hpj", "tkdn_barang", "tkdn_jasa", "knb")


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ExtractionStatus(StrEnum):
    EXTRACTED = "EXTRACTED"
    MISSING = "MISSING"
    INVALID = "INVALID"
    AMBIGUOUS = "AMBIGUOUS"


class SourceLocation(ContractModel):
    document_id: Identity
    page: Annotated[int, Field(strict=True, ge=1)] | None = None
    raw_text: StrictStr | None = None


class ExtractedField(ContractModel):
    raw_value: StrictStr | None
    normalized_value: DecimalString | None
    source: SourceLocation | None = None
    extraction_status: ExtractionStatus

    @model_validator(mode="after")
    def validate_normalization(self) -> Self:
        if self.extraction_status == ExtractionStatus.EXTRACTED:
            if self.normalized_value is None:
                raise ValueError("EXTRACTED requires a normalized value")
        elif self.extraction_status in (
            ExtractionStatus.MISSING,
            ExtractionStatus.INVALID,
        ):
            if self.normalized_value is not None:
                raise ValueError("MISSING/INVALID must have no normalized value")
        return self


class FormA5ExtractionPayload(ContractModel):
    hpb: ExtractedField
    hpj: ExtractedField
    tkdn_barang: ExtractedField
    tkdn_jasa: ExtractedField
    knb: ExtractedField
    detected_vendor_name: StrictStr | None = None


class FormA5Identity(ContractModel):
    """Identifiers assigned by the application, not by the extractor."""

    procurement_id: Identity
    vendor_id: Identity
    vendor_name: Identity
    source_document_id: Identity


class FormA5ExtractionCandidate(FormA5Identity):
    """Application-owned identity envelope; never accepted by domain mappers."""

    payload: FormA5ExtractionPayload

    @model_validator(mode="after")
    def validate_document_provenance(self) -> Self:
        for name in A5_FIELDS:
            source = getattr(self.payload, name).source
            if source is not None and source.document_id != self.source_document_id:
                raise ValueError("Field provenance must reference the bound document")
        return self
