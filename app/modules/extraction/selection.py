"""Picks the Form A5 provider from server settings; requests cannot choose.

The local reader is the default. Novita and Gemini send the document to a
service outside PRISM, so they also need `PRISM_EXTRACTION_EXTERNAL_ALLOWED`
(DEC-021: permission to use a document is not permission to send it out).
"""

from app.core.config import Settings
from app.modules.a5_intake.gemini import GeminiA5Intelligence
from app.modules.hea.contracts.diagnostics import DiagnosticFormA5Extractor

from .contracts import FormA5Provider
from .providers.disabled import DisabledProvider
from .providers.gemini import GeminiProvider
from .providers.local import LocalReaderProvider
from .providers.novita import NovitaProvider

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
    return GeminiProvider(
        GeminiA5Intelligence(
            settings.gemini_api_key.get_secret_value(), settings.document_ai_model
        )
    )
