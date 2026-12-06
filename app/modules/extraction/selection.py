"""Picks the Form A5 provider from server settings; requests cannot choose.

The local reader is the default. Novita and Gemini send the document to a
service outside PRISM, so they also need `PRISM_EXTRACTION_EXTERNAL_ALLOWED`
(DEC-021: permission to use a document is not permission to send it out).
Gemini is backed by the local reader: when Gemini keeps failing or answers
with nothing usable, the local reader reads the same PDF.
"""

from app.core.config import Settings
from app.modules.hea.contracts.diagnostics import DiagnosticFormA5Extractor

from .contracts import FormA5Provider, VendorNameFinder
from .providers.disabled import DisabledProvider
from .providers.fallback import WithFallback
from .providers.gemini import GeminiProvider
from .providers.local import LocalReaderProvider
from .providers.novita import NovitaProvider
from .service import FormA5Extraction
from .spreadsheet import SpreadsheetReader
from .spreadsheet.stored import ReadingStore
from .structured import StructuredClient

PROVIDERS = ("local", "novita", "gemini")
# One answer names every row of the tables.
SPREADSHEET_REPLY_BYTES = 4 * 1024 * 1024


def select_provider(
    settings: Settings, local_reader: DiagnosticFormA5Extractor
) -> FormA5Provider:
    chosen = settings.extraction_provider
    if chosen == "local":
        return LocalReaderProvider(local_reader)
    if not settings.extraction_external_allowed:
        return DisabledProvider(chosen)
    if chosen == "novita":
        return NovitaProvider(settings.novita_url, settings.novita_model)
    return WithFallback(_gemini(settings), LocalReaderProvider(local_reader))


def select_vendor_finder(settings: Settings) -> VendorNameFinder | None:
    """Gemini reads a Rincian Penawaran's Vendor only where it reads Form A5;
    otherwise no one does, and that Vendor stays unknown."""
    if (
        settings.extraction_provider != "gemini"
        or not settings.extraction_external_allowed
    ):
        return None
    return _gemini(settings)


def _gemini(settings: Settings) -> GeminiProvider:
    return GeminiProvider(
        settings.gemini_api_key.get_secret_value(),
        settings.gemini_model,
        thinking_level=settings.gemini_thinking_level,
        attempt_seconds=settings.gemini_attempt_seconds,
        deadline_seconds=settings.gemini_deadline_seconds,
        max_attempts=settings.gemini_max_attempts,
        concurrency=settings.gemini_concurrency,
    )


def build_extraction(
    settings: Settings,
    local_reader: DiagnosticFormA5Extractor,
    provider: FormA5Provider | None = None,
) -> FormA5Extraction:
    """The seam the routes use, with its one-reading-per-file memory."""
    return FormA5Extraction(
        provider or select_provider(settings, local_reader),
        cache_entries=settings.extraction_cache_entries,
        cache_seconds=settings.extraction_cache_seconds,
    )


def select_embedding_client(settings: Settings) -> GeminiProvider:
    """Gemini with the embedding model, for Acuan Mirip (DEC-031), with the
    time limits and retries of Form A5. Nothing is sent unless the search is
    on (`bank_data_oe.infrastructure.embeddings.build_similar_search`)."""
    return GeminiProvider(
        settings.gemini_api_key.get_secret_value(),
        settings.embedding_model,
        attempt_seconds=settings.gemini_attempt_seconds,
        deadline_seconds=settings.gemini_deadline_seconds,
        max_attempts=settings.gemini_max_attempts,
        concurrency=settings.gemini_concurrency,
    )


def select_spreadsheet_client(settings: Settings) -> GeminiProvider:
    """Gemini with the spreadsheet model. Nothing is sent unless the reader is
    allowed to (`extraction_external_allowed`)."""
    return GeminiProvider(
        settings.gemini_api_key.get_secret_value(),
        settings.spreadsheet_model,
        thinking_level=settings.spreadsheet_thinking_level,
        attempt_seconds=settings.spreadsheet_attempt_seconds,
        # One request; the reader limits the whole reading.
        deadline_seconds=settings.spreadsheet_request_seconds,
        max_attempts=settings.gemini_max_attempts,
        concurrency=settings.gemini_concurrency,
        max_reply_bytes=SPREADSHEET_REPLY_BYTES,
    )


def build_spreadsheet_reader(
    settings: Settings,
    client: StructuredClient | None = None,
    store: ReadingStore | None = None,
) -> SpreadsheetReader:
    """The OE and Rincian Penawaran reader the routes use, keeping its answers
    in `store`. Off unless external providers are allowed (DEC-021, DEC-028),
    whatever the client. The thinking level is the Gemini client's own."""
    return SpreadsheetReader(
        client or select_spreadsheet_client(settings),
        external_allowed=settings.extraction_external_allowed,
        max_bytes=settings.max_spreadsheet_bytes,
        store=store,
        asked_with=settings.spreadsheet_thinking_level if client is None else "",
        part_rows=settings.spreadsheet_part_rows,
        deadline_seconds=settings.spreadsheet_deadline_seconds,
    )
