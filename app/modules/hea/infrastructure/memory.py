"""Single-process, per-instance temporary storage. Restart loses all records."""

from collections.abc import Iterator
from contextlib import contextmanager
from threading import RLock

from ..application.models import (
    EvaluationSnapshot,
    PreferenceRecord,
    Procurement,
    ReviewRecord,
    Vendor,
)
from ..contracts.extraction import FormA5Identity


class InMemoryHEARepository:
    def __init__(self) -> None:
        self._lock = RLock()
        self._procurements: dict[str, Procurement] = {}
        self._vendors: dict[str, Vendor] = {}
        self._documents: dict[str, FormA5Identity] = {}
        self._reviews: dict[str, ReviewRecord] = {}
        self._preferences: dict[str, PreferenceRecord] = {}
        self._evaluations: dict[str, EvaluationSnapshot] = {}
        self._quarantined_documents: set[str] = set()
        self._quarantined_reviews: set[str] = set()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        # Every use case checks and replaces immutable records under this lock.
        with self._lock:
            yield

    def get_procurement(self, procurement_id: str) -> Procurement | None:
        return self._procurements.get(procurement_id)

    def put_procurement(self, record: Procurement) -> None:
        self._procurements[record.procurement_id] = record

    def get_vendor(self, vendor_id: str) -> Vendor | None:
        return self._vendors.get(vendor_id)

    def put_vendor(self, record: Vendor) -> None:
        self._vendors[record.vendor_id] = record

    def vendors(self, procurement_id: str) -> tuple[Vendor, ...]:
        return tuple(
            v for v in self._vendors.values() if v.procurement_id == procurement_id
        )

    def get_document(self, document_id: str) -> FormA5Identity | None:
        if document_id in self._quarantined_documents:
            return None
        return self._documents.get(document_id)

    def put_document(self, record: FormA5Identity) -> None:
        self._documents[record.source_document_id] = record

    def documents(self, procurement_id: str) -> tuple[FormA5Identity, ...]:
        return tuple(
            d
            for d in self._documents.values()
            if d.procurement_id == procurement_id
            and d.source_document_id not in self._quarantined_documents
        )

    def _rollback_document_publication(self, document_id: str) -> None:
        # Only new ingress IDs enter this context. Never remove review history.
        if document_id in self._reviews or any(
            any(d.document_id == document_id for d in record.documents)
            for record in self._evaluations.values()
        ):
            raise RuntimeError("Referenced document cannot be rolled back")
        self._documents.pop(document_id, None)

    @contextmanager
    def document_publication(self, document_id: str) -> Iterator[None]:
        with self._lock:
            if (
                document_id in self._documents
                or document_id in self._quarantined_documents
            ):
                raise ValueError("Document reference already exists")
            try:
                yield
            except BaseException:
                self._quarantined_documents.add(document_id)
                self._rollback_document_publication(document_id)
                raise

    def repair_document_publication(self, document_id: str) -> None:
        with self._lock:
            if document_id not in self._quarantined_documents:
                return
            self._rollback_document_publication(document_id)
            self._quarantined_documents.discard(document_id)

    def get_review(self, document_id: str) -> ReviewRecord | None:
        if document_id in self._quarantined_reviews:
            return None
        return self._reviews.get(document_id)

    def _rollback_review_publication(self, document_id: str) -> None:
        self._reviews.pop(document_id, None)

    @contextmanager
    def review_publication(self, document_id: str) -> Iterator[None]:
        with self._lock:
            if document_id in self._reviews or document_id in self._quarantined_reviews:
                raise RuntimeError("Review publication unavailable")
            try:
                yield
            except BaseException:
                self._quarantined_reviews.add(document_id)
                self._rollback_review_publication(document_id)
                self._quarantined_reviews.discard(document_id)
                raise

    def repair_review_publication(self, document_id: str) -> None:
        with self._lock:
            if document_id in self._quarantined_reviews:
                self._rollback_review_publication(document_id)
                self._quarantined_reviews.discard(document_id)

    def put_review(self, record: ReviewRecord) -> None:
        self._reviews[record.candidate.source_document_id] = record

    def get_preferences(self, procurement_id: str) -> PreferenceRecord:
        return self._preferences.get(procurement_id, PreferenceRecord(procurement_id))

    def put_preferences(self, record: PreferenceRecord) -> None:
        self._preferences[record.procurement_id] = record

    def get_evaluation(self, evaluation_id: str) -> EvaluationSnapshot | None:
        return self._evaluations.get(evaluation_id)

    def put_evaluation(self, record: EvaluationSnapshot) -> None:
        self._evaluations[record.result.evaluation_id] = record

    def evaluations(self, procurement_id: str) -> tuple[EvaluationSnapshot, ...]:
        return tuple(
            e
            for e in self._evaluations.values()
            if e.result.procurement_id == procurement_id
        )
