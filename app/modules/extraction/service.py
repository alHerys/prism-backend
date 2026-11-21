"""One Form A5 extraction seam in front of whichever provider the server selects.

The provider's failure never escapes: the caller gets a FAILED result and keeps
the upload. Logs carry only the provider name and a code, never document text
or figures.

One reading per file: a result is kept in this process's memory by the PDF's
SHA-256, bounded in entries and age, and requests for a PDF already being read
wait for that reading. The drop area reads a PDF before its Vendor exists and
the upload reads it again; both get the same candidate, so a model answering
differently the second time cannot make the review refuse the table the
Evaluator saw. Failed readings are kept too, for the same reason. The memory is
per process: the server runs one uvicorn process (Dockerfile), and with more
processes or replicas each would read once on its own.
"""

import asyncio
import hashlib
import logging
import time
from collections import OrderedDict
from collections.abc import Callable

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
    def __init__(
        self,
        provider: FormA5Provider,
        *,
        cache_entries: int = 256,
        cache_seconds: float = 8 * 3600,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.provider = provider
        self.cache_entries = cache_entries
        self.cache_seconds = cache_seconds
        self.clock = clock
        self._kept: OrderedDict[str, tuple[float, ExtractionResult]] = OrderedDict()
        self._reading: dict[str, asyncio.Future[ExtractionResult]] = {}

    @property
    def provider_name(self) -> str:
        return self.provider.name

    async def run(self, content: bytes) -> ExtractionResult:
        key = hashlib.sha256(content).hexdigest()
        kept = self._kept.get(key)
        if kept is not None:
            if self.clock() - kept[0] < self.cache_seconds:
                return kept[1]
            del self._kept[key]
        reading = self._reading.get(key)
        if reading is None:
            reading = asyncio.ensure_future(self._read_and_keep(key, content))
            self._reading[key] = reading
        # A request that goes away does not cancel a reading others may need.
        return await asyncio.shield(reading)

    async def _read_and_keep(self, key: str, content: bytes) -> ExtractionResult:
        try:
            result = await self._read(content)
            if self.cache_entries > 0:
                self._kept[key] = (self.clock(), result)
                while len(self._kept) > self.cache_entries:
                    self._kept.popitem(last=False)
            return result
        finally:
            self._reading.pop(key, None)

    async def _read(self, content: bytes) -> ExtractionResult:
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
            provider=output.provider or name,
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
