"""Per-application demo metadata, with rollback and quarantined failed ingress."""

from collections.abc import Iterator
from contextlib import contextmanager

from ..contracts import DocumentMetadata


class InMemoryDocumentRepository:
    def __init__(self):
        self._records: dict[str, DocumentMetadata] = {}
        self._quarantined: set[str] = set()

    def put(self, record: DocumentMetadata) -> None:
        self._records[record.document_id] = record

    def get(self, document_id: str) -> DocumentMetadata | None:
        return (
            None if document_id in self._quarantined else self._records.get(document_id)
        )

    def records(self, procurement_id: str) -> tuple[DocumentMetadata, ...]:
        return tuple(
            r
            for key, r in self._records.items()
            if key not in self._quarantined and r.procurement_id == procurement_id
        )

    def _rollback(self, document_id: str) -> None:
        self._records.pop(document_id, None)

    @contextmanager
    def publication(self, document_id: str) -> Iterator[None]:
        if document_id in self._records:
            raise ValueError("Reference already exists")
        try:
            yield
        except BaseException:
            self.quarantine(document_id)
            self._rollback(document_id)
            raise

    def quarantine(self, document_id: str) -> None:
        self._quarantined.add(document_id)

    def repair(self, document_id: str) -> None:
        if document_id not in self._quarantined:
            return
        self._rollback(document_id)
        self._quarantined.discard(document_id)
