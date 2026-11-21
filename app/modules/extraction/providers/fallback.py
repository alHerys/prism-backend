"""An external provider backed by the local reader.

When the primary provider fails after its own retries, or answers with nothing
usable, the local reader reads the same PDF. The output names the provider that
actually produced the candidate. When both fail, the primary's code stands; the
upload still succeeds and the Evaluator types the figures.
"""

import asyncio
import logging

from ..contracts import ExtractionFailed, FormA5Provider, ProviderOutput

logger = logging.getLogger("app.extraction")


class WithFallback:
    def __init__(self, primary: FormA5Provider, fallback: FormA5Provider):
        self.primary = primary
        self.fallback = fallback
        self.name = primary.name

    async def extract(self, content: bytes) -> ProviderOutput:
        try:
            output = await self.primary.extract(content)
            return output.model_copy(update={"provider": self.primary.name})
        except asyncio.CancelledError:
            raise
        except ExtractionFailed as failure:
            code = failure.code
        except Exception as exc:
            # The exception text may quote the document; keep its type only.
            logger.warning(
                "FORM_A5_PROVIDER_ERROR provider=%s type=%s",
                self.primary.name,
                type(exc).__name__,
            )
            code = "PROVIDER_ERROR"
        logger.warning(
            "FORM_A5_FALLBACK primary=%s code=%s fallback=%s",
            self.primary.name,
            code,
            self.fallback.name,
        )
        try:
            output = await self.fallback.extract(content)
        except ExtractionFailed as failure:
            logger.info(
                "FORM_A5_FALLBACK_FAILED fallback=%s code=%s",
                self.fallback.name,
                failure.code,
            )
            raise ExtractionFailed(code) from failure
        return output.model_copy(update={"provider": self.fallback.name})
