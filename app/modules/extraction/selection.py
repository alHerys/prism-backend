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

PROVIDERS = ("local", "novita", "gemini")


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
