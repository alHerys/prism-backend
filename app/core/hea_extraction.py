"""Compose source ownership, isolated parser, and atomic reviewed-candidate ingress."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import ValidationError

from app.modules.documents.application.service import DocumentService
from app.modules.documents.contracts import DocumentError, DocumentRole
from app.modules.hea.application.models import ExtractionRun, HEAApplicationError
from app.modules.hea.application.service import HEAService
from app.modules.hea.contracts.diagnostics import (
    DiagnosticFormA5Extractor,
    ExtractionOutcome,
)


class HEAExtractionService:
    def __init__(
        self,
        documents: DocumentService,
        hea: HEAService,
        extractor: DiagnosticFormA5Extractor,
        parser_version: str,
    ):
        self.documents = documents
        self.hea = hea
        self.extractor = extractor
        self.parser_version = parser_version

    def _check_candidate(self, procurement_id, document_id, metadata):
        with self.hea.repository.transaction():
            identity = self.hea._document(procurement_id, document_id)
            if (
                metadata.document_id != identity.source_document_id
                or metadata.procurement_id != identity.procurement_id
                or metadata.vendor_id != identity.vendor_id
                or metadata.content_type != "application/pdf"
            ):
                raise DocumentError("DOCUMENT_IDENTITY_MISMATCH", 409)
            if self.hea.repository.get_review(document_id) is not None:
                raise HEAApplicationError(
                    "CANDIDATE_ALREADY_REGISTERED", category="conflict"
                )

    async def extract(self, procurement_id: str, document_id: str):
        metadata = self.documents.get(procurement_id, document_id)
        if metadata.role != DocumentRole.FORM_A5:
            raise DocumentError("DOCUMENT_ROLE_NOT_EXTRACTABLE", 422)
        self._check_candidate(procurement_id, document_id, metadata)
        content = self.documents.read_content(procurement_id, document_id)
        started = datetime.now(UTC)
        try:
            outcome = await self.extractor.extract_with_diagnostics(
                document_id=document_id,
                pdf_content=content,
            )
        except DocumentError, asyncio.CancelledError:
            raise
        except Exception as exc:
            raise DocumentError("EXTRACTION_ADAPTER_FAILED", 503) from exc
        try:
            if not isinstance(outcome, ExtractionOutcome):
                raise AttributeError("Invalid extraction outcome")
            outcome = ExtractionOutcome.model_validate(outcome.model_dump())
        except (ValidationError, AttributeError) as exc:
            raise DocumentError("EXTRACTION_RESULT_INVALID", 503) from exc
        run = ExtractionRun(
            str(uuid4()),
            document_id,
            metadata.sha256,
            self.parser_version,
            started,
            datetime.now(UTC),
            outcome.notes,
        )
        # Fixed order: source lock first, HEA lock second. No await in publication.
        with self.documents.source_guard(procurement_id, document_id) as (current, _):
            if current != metadata:
                raise DocumentError("DOCUMENT_CONTENT_INTEGRITY_FAILED", 409)
            with self.hea.repository.transaction():
                self._check_candidate(procurement_id, document_id, metadata)
                try:
                    with self.hea.repository.review_publication(document_id):
                        return self.hea.register_candidate(
                            procurement_id,
                            document_id,
                            outcome.payload,
                            extraction_run=run,
                        )
                except HEAApplicationError:
                    raise
                except Exception as exc:
                    raise DocumentError("EXTRACTION_PUBLICATION_FAILED", 503) from exc
