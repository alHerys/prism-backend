"""Optional immutable diagnostics; the original extractor protocol stays unchanged."""

from typing import Literal, Protocol

from pydantic import Field

from .extraction import ContractModel, FormA5ExtractionPayload, SourceLocation


class ExtractionNote(ContractModel):
    code: Literal[
        "SUBTOTAL_MISMATCH",
        "SUBTOTAL_UNREADABLE",
        "TEXT_NOT_AVAILABLE",
        "UNSUPPORTED_LAYOUT",
        "UNSUPPORTED_FORM_USAGE",
    ]
    field: str = Field(max_length=32)
    source: SourceLocation | None = None


class ExtractionOutcome(ContractModel):
    payload: FormA5ExtractionPayload
    notes: tuple[ExtractionNote, ...] = Field(max_length=32)


class DiagnosticFormA5Extractor(Protocol):
    async def extract_with_diagnostics(
        self, *, document_id: str, pdf_content: bytes
    ) -> ExtractionOutcome: ...
