"""Novita's implementation supplies this interface; no provider SDK imports."""

from typing import Protocol

from .extraction import FormA5ExtractionPayload, Identity


class FormA5Extractor(Protocol):
    async def extract(
        self, *, document_id: Identity, pdf_content: bytes
    ) -> FormA5ExtractionPayload:
        """Return candidates; the application binds procurement/vendor identity.

        Source document IDs must match document_id. Actual upload validation and
        extraction/provider error handling are implemented in later packages.
        """
        ...
