"""Owned upload publication and trace-preserving explicit source cleanup."""

import hashlib
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import RLock
from uuid import uuid4

from ..contracts import DocumentError, DocumentMetadata, DocumentRole, StorageState
from .ports import ContentValidator, DocumentRepository, OwnerDirectory, SourceStorage


@dataclass(frozen=True)
class PendingRepair:
    document_id: str
    extension: str
    steps: tuple[str, ...]


class DocumentService:
    def __init__(
        self,
        owners: OwnerDirectory,
        repository: DocumentRepository,
        storage: SourceStorage,
        validator: ContentValidator,
        *,
        max_upload_bytes: int = 10 * 1024 * 1024,
    ):
        if max_upload_bytes <= 0:
            raise ValueError("Upload limit must be positive")
        self.owners = owners
        self.repository = repository
        self.storage = storage
        self.max_upload_bytes = max_upload_bytes
        self.validator = validator
        self._lock = RLock()
        self._repairs: dict[str, PendingRepair] = {}
        self._published: dict[str, str] = {}

    def upload(
        self,
        *,
        procurement_id: str,
        vendor_id: str | None,
        role: DocumentRole,
        filename: str,
        content_type: str,
        content: bytes,
    ) -> DocumentMetadata:
        extension, canonical_type = self.validator.describe(filename, content_type)
        if (
            (role == DocumentRole.FORM_A5 and (extension != "pdf" or not vendor_id))
            or (
                role == DocumentRole.OE
                and (extension != "xlsx" or vendor_id is not None)
            )
            or (
                role == DocumentRole.VENDOR_BID
                and (extension != "xlsx" or not vendor_id)
            )
        ):
            raise DocumentError("INVALID_DOCUMENT_ROLE")
        if len(content) > self.max_upload_bytes:
            raise DocumentError("DOCUMENT_TOO_LARGE", 413)
        self.validator.validate(content, extension)
        # Global lock order: DocumentService -> HEA directory. HEA never calls back
        # into DocumentService; both public APIs read under their respective locks.
        with self._lock:
            owner = self.owners.resolve(procurement_id, vendor_id)
            document_id = str(uuid4())
            if (
                document_id in self._published
                or document_id in self._repairs
                or self.repository.get(document_id) is not None
            ):
                # A generated identity collision must not enter compensation for
                # an existing source, review or result.
                raise DocumentError("DOCUMENT_STORAGE_FAILED", 503)
            record = DocumentMetadata(
                document_id=document_id,
                procurement_id=procurement_id,
                vendor_id=vendor_id,
                role=role,
                original_filename=filename,
                content_type=canonical_type,
                byte_size=len(content),
                sha256=hashlib.sha256(content).hexdigest(),
                uploaded_at=datetime.now(UTC),
            )
            try:
                # Journal exists before the first write, including an interrupted
                # staging write or a mutation that raises after taking effect.
                self._repairs[document_id] = PendingRepair(
                    document_id, extension, ("OWNER", "METADATA", "BYTES")
                )
                self.storage.write(document_id, extension, content)
                with self.repository.publication(document_id):
                    publication = (
                        self.owners.publication(owner, document_id)
                        if role == DocumentRole.FORM_A5
                        else nullcontext()
                    )
                    with publication:
                        self.repository.put(record)
                del self._repairs[document_id]
                self._published[document_id] = procurement_id
                return record
            except Exception as exc:
                self.repository.quarantine(document_id)
                self._repair(document_id)
                raise DocumentError("DOCUMENT_STORAGE_FAILED", 503) from exc

    def _record(self, procurement_id: str, document_id: str) -> DocumentMetadata:
        self.owners.resolve(procurement_id, None)
        record = self.repository.get(document_id)
        if record is None or record.procurement_id != procurement_id:
            raise DocumentError("RESOURCE_NOT_FOUND", 404)
        return record

    def get(self, procurement_id: str, document_id: str) -> DocumentMetadata:
        with self._lock:
            return self._record(procurement_id, document_id)

    def list(self, procurement_id: str) -> tuple[DocumentMetadata, ...]:
        with self._lock:
            self.owners.resolve(procurement_id, None)
            return self.repository.records(procurement_id)

    def read_content(self, procurement_id: str, document_id: str) -> bytes:
        with self._lock:
            record = self._record(procurement_id, document_id)
            if record.storage_state == StorageState.CLEANED:
                raise DocumentError("DOCUMENT_CONTENT_UNAVAILABLE", 409)
            try:
                content = self.storage.read(
                    document_id,
                    self.validator.describe(
                        record.original_filename, record.content_type
                    )[0],
                    record.byte_size,
                )
            except OSError as exc:
                raise DocumentError("DOCUMENT_CONTENT_UNAVAILABLE", 409) from exc
            if (
                len(content) != record.byte_size
                or hashlib.sha256(content).hexdigest() != record.sha256
            ):
                raise DocumentError("DOCUMENT_CONTENT_INTEGRITY_FAILED", 409)
            return content

    @contextmanager
    def source_guard(self, procurement_id: str, document_id: str):
        """Revalidate actual immutable source while holding the publication lock."""
        with self._lock:
            record = self._record(procurement_id, document_id)
            content = self.read_content(procurement_id, document_id)
            yield record, content

    def cleanup(self, procurement_id: str, document_id: str) -> DocumentMetadata:
        """Internal explicit cleanup; retain all source identities and review traces."""
        with self._lock:
            record = self._record(procurement_id, document_id)
            if record.storage_state == StorageState.CLEANED:
                return record
            extension = self.validator.describe(
                record.original_filename, record.content_type
            )[0]
            try:
                self.storage.remove(document_id, extension)
            except OSError as exc:
                raise DocumentError("DOCUMENT_STORAGE_FAILED", 503) from exc
            cleaned = record.model_copy(
                update={
                    "storage_state": StorageState.CLEANED,
                    "cleaned_at": datetime.now(UTC),
                }
            )
            self.repository.put(cleaned)
            return cleaned

    @property
    def pending_repairs(self) -> tuple[PendingRepair, ...]:
        with self._lock:
            return tuple(self._repairs.values())

    def _repair(self, document_id: str) -> None:
        pending = self._repairs[document_id]
        remaining = []
        operations = {
            "OWNER": lambda: self.owners.repair(document_id),
            "METADATA": lambda: self.repository.repair(document_id),
            "BYTES": lambda: self.storage.remove(document_id, pending.extension),
        }
        for step in pending.steps:
            try:
                operations[step]()
            except Exception:
                remaining.append(step)
        if remaining:
            self._repairs[document_id] = PendingRepair(
                document_id, pending.extension, tuple(remaining)
            )
        else:
            del self._repairs[document_id]

    def retry_cleanup_orphans(self) -> tuple[PendingRepair, ...]:
        with self._lock:
            for document_id in tuple(self._repairs):
                self._repair(document_id)
            return self.pending_repairs

    def close(self) -> None:
        # Never scan arbitrary .runtime folders. Only records from this app/session.
        with self._lock:
            self.retry_cleanup_orphans()
            for document_id, procurement_id in tuple(self._published.items()):
                try:
                    self.cleanup(procurement_id, document_id)
                except Exception:
                    continue
            try:
                self.storage.close_session()
            except OSError:
                pass
