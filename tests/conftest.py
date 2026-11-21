"""Independent synthetic HEA fixtures, never derived from internal documents."""

import pytest

from app.modules.hea.application.service import HEAService
from app.modules.hea.contracts.extraction import A5_FIELDS, FormA5ExtractionPayload
from app.modules.hea.infrastructure.memory import InMemoryHEARepository
from tests.database import point_application_at_test_database

pytest_plugins = ["tests.database"]

point_application_at_test_database()


@pytest.fixture
def hea_setup():
    service = HEAService(InMemoryHEARepository())
    procurement = service.create_procurement("Synthetic procurement")
    vendor = service.create_vendor(procurement.procurement_id, "Synthetic vendor")
    document = service.allocate_document(procurement.procurement_id, vendor.vendor_id)
    return service, procurement, vendor, document


@pytest.fixture
def payload_factory():
    def build(document_id, **overrides):
        numbers = dict(
            hpb="120.00", hpj="210", tkdn_barang="0.5", tkdn_jasa="0.5", knb="7"
        )
        payload = {
            f: {
                "raw_value": numbers[f],
                "normalized_value": numbers[f],
                "extraction_status": "EXTRACTED",
                "source": {
                    "document_id": document_id,
                    "page": 1,
                    "raw_text": "Fictional evidence",
                },
            }
            for f in A5_FIELDS
        }
        for field, changes in overrides.items():
            if field in A5_FIELDS:
                payload[field].update(changes)
            else:
                payload[field] = changes
        return FormA5ExtractionPayload.model_validate(payload)

    return build


@pytest.fixture
def registered(hea_setup, payload_factory):
    service, procurement, vendor, document = hea_setup
    record = service.register_candidate(
        procurement.procurement_id,
        document.source_document_id,
        payload_factory(document.source_document_id),
    )
    return service, procurement, vendor, document, record
