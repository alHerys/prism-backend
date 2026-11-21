"""The local reader without AI: the text-layer Form A5 parser in a subprocess.

Its output (data-contracts §4 fields with status) is translated into the PRISM
candidate. It reads the five figures from page 1 and never the Komponen Biaya
table, so `komponen_biaya` stays empty.
"""

import asyncio
import uuid
from decimal import Decimal

from app.modules.documents.contracts import DocumentError
from app.modules.hea.contracts.diagnostics import (
    DiagnosticFormA5Extractor,
    ExtractionOutcome,
)
from app.modules.hea.contracts.extraction import ExtractedField, ExtractionStatus

from ..contracts import (
    A5_FIGURES,
    DECIMAL,
    MISSING,
    Evidence,
    ExtractionFailed,
    FormA5Candidate,
    ProviderOutput,
)

# Notes about one whole document mean nothing was read.
DOCUMENT_NOTES = ("TEXT_NOT_AVAILABLE", "UNSUPPORTED_LAYOUT", "UNSUPPORTED_FORM_USAGE")
NOTE_WARNINGS = {
    "SUBTOTAL_MISMATCH": "Sub jumlah pada Form A5 tidak cocok; periksa angka.",
    "SUBTOTAL_UNREADABLE": "Sub jumlah pada Form A5 belum dapat dibaca; periksa angka.",
}


def _evidence(field: ExtractedField, ratio: bool) -> Evidence:
    quote = field.raw_value[:500] if field.raw_value else None
    page = field.source.page if field.source is not None else None
    if page is not None and page > 500:
        page = None
    value = field.normalized_value
    if field.extraction_status != ExtractionStatus.EXTRACTED or value is None:
        value = None
    elif not DECIMAL.fullmatch(value) or (ratio and Decimal(value) > 1):
        # A figure outside the contract is left for the Evaluator, with its quote.
        value = None
    if value is None and quote is None:
        return MISSING
    return Evidence(value=value, quote=quote, page=page)


def translate(outcome: ExtractionOutcome) -> ProviderOutput:
    payload = outcome.payload
    fields = {name: getattr(payload, name) for name in A5_FIGURES}
    document_note = next(
        (note.code for note in outcome.notes if note.code in DOCUMENT_NOTES), None
    )
    if document_note and all(
        f.extraction_status == ExtractionStatus.MISSING for f in fields.values()
    ):
        raise ExtractionFailed(document_note)
    warnings: list[str] = []
    for name, field in fields.items():
        if field.extraction_status == ExtractionStatus.AMBIGUOUS:
            warnings.append(f"Nilai {name} terbaca lebih dari satu; periksa Form A5.")
        elif field.extraction_status == ExtractionStatus.INVALID:
            warnings.append(
                f"Nilai {name} tidak terbaca sebagai angka; periksa Form A5."
            )
    for note in outcome.notes:
        if note.code in NOTE_WARNINGS:
            warnings.append(NOTE_WARNINGS[note.code])
    vendor = (payload.detected_vendor_name or "").strip()
    if len(vendor) > 200 or any(ord(c) < 32 for c in vendor):
        vendor = ""
    candidate = FormA5Candidate(
        vendor_name=vendor or None,
        vendor_quote=vendor or None,
        **{
            name: _evidence(field, name.startswith("tkdn"))
            for name, field in fields.items()
        },
        komponen_biaya=None,
    )
    return ProviderOutput(candidate=candidate, warnings=tuple(dict.fromkeys(warnings)))


class LocalReaderProvider:
    """Runs one reading at a time; later uploads wait their turn instead of failing."""

    name = "local"

    def __init__(
        self, extractor: DiagnosticFormA5Extractor, *, wait_seconds: float = 60
    ):
        self.extractor = extractor
        self.wait_seconds = wait_seconds
        self._turn = asyncio.Lock()

    async def extract(self, content: bytes) -> ProviderOutput:
        try:
            async with asyncio.timeout(self.wait_seconds):
                await self._turn.acquire()
        except TimeoutError as exc:
            raise ExtractionFailed("EXTRACTION_CAPACITY_BUSY") from exc
        try:
            outcome = await self.extractor.extract_with_diagnostics(
                document_id=str(uuid.uuid4()), pdf_content=content
            )
        except DocumentError as error:
            raise ExtractionFailed(error.code) from error
        finally:
            self._turn.release()
        return translate(outcome)
