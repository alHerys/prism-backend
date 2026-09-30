"""Demo composition bridge; document application does not import HEA objects."""

from collections.abc import Iterator
from contextlib import contextmanager

from app.modules.documents.application.ports import Owner
from app.modules.documents.contracts import DocumentError
from app.modules.hea.application.service import HEAService
from app.modules.hea.contracts.extraction import FormA5Identity
from app.modules.hea.infrastructure.memory import InMemoryHEARepository


class HEAOwnerDirectory:
    def __init__(self, hea: HEAService):
        self.hea = hea
        # Demo composition deliberately uses the concrete temporary adapter.
        if not isinstance(hea.repository, InMemoryHEARepository):
            raise TypeError("Document ingress requires a publication-capable directory")
        self.repository = hea.repository

    def resolve(self, procurement_id: str, vendor_id: str | None) -> Owner:
        with self.repository.transaction():
            if self.repository.get_procurement(procurement_id) is None:
                raise DocumentError("RESOURCE_NOT_FOUND", 404)
            vendor = self.repository.get_vendor(vendor_id) if vendor_id else None
            if vendor_id and (
                vendor is None or vendor.procurement_id != procurement_id
            ):
                raise DocumentError("RESOURCE_NOT_FOUND", 404)
            return Owner(procurement_id, vendor_id, vendor.name if vendor else None)

    @contextmanager
    def publication(self, owner: Owner, document_id: str) -> Iterator[None]:
        with self.repository.document_publication(document_id):
            # Ownership recheck occurs while the publication lock is held.
            resolved = self.resolve(owner.procurement_id, owner.vendor_id)
            if (
                resolved != owner
                or owner.vendor_id is None
                or owner.vendor_name is None
            ):
                raise DocumentError("RESOURCE_NOT_FOUND", 404)
            self.repository.put_document(
                FormA5Identity(
                    procurement_id=owner.procurement_id,
                    vendor_id=owner.vendor_id,
                    vendor_name=owner.vendor_name,
                    source_document_id=document_id,
                )
            )
            yield

    def repair(self, document_id: str) -> None:
        self.repository.repair_document_publication(document_id)
