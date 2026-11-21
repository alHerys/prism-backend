"""One Form A5 extraction seam in front of whichever provider the server selects.

The provider's failure never escapes: the caller gets a FAILED result and keeps
the upload. Logs carry only the provider name and a code, never document text
or figures.
"""

import asyncio
import logging

from .contracts import (
    A5_FIGURES,
    ExtractionFailed,
    ExtractionResult,
    FormA5Provider,
)

logger = logging.getLogger("app.extraction")

UNREAD = "Form A5 belum dapat dibaca otomatis. Isi angka dari dokumen."


def review_warnings(result: ExtractionResult) -> list[str]:
    """Warnings the Evaluator sees: the provider's, then any gap in the candidate."""
    warnings = list(result.warnings)
    candidate = result.candidate
    if candidate is None:
        return warnings or [UNREAD]
    if not candidate.vendor_name:
        warnings.append("Nama vendor belum dapat dipastikan; periksa Form A5.")
    for field in A5_FIGURES:
        evidence = getattr(candidate, field)
        if evidence.value is None:
            warnings.append(f"Nilai {field} perlu dilengkapi dari dokumen sumber.")
        elif evidence.quote is None or evidence.page is None:
            warnings.append(f"Bukti sumber {field} perlu diperiksa.")
    return list(dict.fromkeys(warnings))


class FormA5Extraction:
    def __init__(self, provider: FormA5Provider):
        self.provider = provider

    @property
    def provider_name(self) -> str:
        return self.provider.name

    async def run(self, content: bytes) -> ExtractionResult:
        name = self.provider.name
        try:
            output = await self.provider.extract(content)
        except asyncio.CancelledError:
            raise
        except ExtractionFailed as failure:
            logger.info(
                "FORM_A5_EXTRACTION_FAILED provider=%s code=%s", name, failure.code
            )
            return self._failed(failure.code)
        except Exception as exc:
            # The exception text may quote the document; log its type only.
            logger.warning(
                "FORM_A5_EXTRACTION_FAILED provider=%s code=PROVIDER_ERROR type=%s",
                name,
                type(exc).__name__,
            )
            return self._failed("PROVIDER_ERROR")
        result = ExtractionResult(
            provider=name,
            status="EXTRACTED",
            candidate=output.candidate,
            warnings=output.warnings,
        )
        return result.model_copy(update={"warnings": tuple(review_warnings(result))})

    def _failed(self, code: str) -> ExtractionResult:
        return ExtractionResult(
            provider=self.provider.name,
            status="FAILED",
            candidate=None,
            warnings=(UNREAD,),
            failure_code=code,
        )
