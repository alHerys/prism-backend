import asyncio
import json

import pytest
from pydantic import ValidationError

from app.modules.hea.contracts.extraction import (
    A5_FIELDS,
    ExtractedField,
    FormA5ExtractionCandidate,
    FormA5ExtractionPayload,
    SourceLocation,
)
from app.modules.hea.contracts.ports import FormA5Extractor


def field(value="100.00", status="EXTRACTED"):
    return {
        "raw_value": "source text",
        "normalized_value": value,
        "source": {"document_id": "synthetic-doc", "page": 1, "raw_text": "evidence"},
        "extraction_status": status,
    }


@pytest.fixture
def payload_data():
    return {
        name: field("0.5" if name.startswith("tkdn") else "100.00")
        for name in A5_FIELDS
    }


def candidate(payload):
    return FormA5ExtractionCandidate(
        procurement_id="synthetic-proc",
        vendor_id="synthetic-vendor",
        vendor_name="Synthetic vendor",
        source_document_id="synthetic-doc",
        payload=payload,
    )


def test_json_roundtrip_preserves_original_values_and_evidence(payload_data):
    original = candidate(FormA5ExtractionPayload.model_validate(payload_data))
    wire = original.model_dump_json()
    assert FormA5ExtractionCandidate.model_validate_json(wire) == original
    data = json.loads(wire)
    assert data["payload"]["hpb"]["normalized_value"] == "100.00"
    assert data["payload"]["hpb"]["raw_value"] == "source text"
    assert data["payload"]["hpb"]["source"]["page"] == 1
    assert "review_status" not in data


@pytest.mark.parametrize("status", ["MISSING", "INVALID", "AMBIGUOUS"])
def test_unreadable_field_preserves_raw_value_without_zero(status):
    result = ExtractedField.model_validate(field(None, status))
    assert result.normalized_value is None
    assert result.raw_value == "source text"
    assert result.extraction_status == status


def test_ambiguous_numeric_value_is_still_candidate():
    assert (
        ExtractedField.model_validate(field("100", "AMBIGUOUS")).normalized_value
        == "100"
    )


@pytest.mark.parametrize(
    "value",
    [
        100,
        1.5,
        True,
        False,
        "NaN",
        "sNaN",
        "Infinity",
        "-Infinity",
        "1,000",
        " 1",
        "",
        "1_000",
    ],
)
def test_invalid_decimal_boundaries_in_python_and_json(value):
    with pytest.raises(ValidationError):
        ExtractedField.model_validate(field(value))
    with pytest.raises(ValidationError):
        ExtractedField.model_validate_json(json.dumps(field(value)))


@pytest.mark.parametrize(
    "value", ["0", "-1", "+1.20", "1e3", "0.00000000000000000000001"]
)
def test_numeric_candidate_does_not_invent_business_acceptance(value):
    # Domain business checks run only after review, not during extraction parsing.
    assert ExtractedField.model_validate(field(value)).normalized_value == value


@pytest.mark.parametrize("page", [0, -1, True, 1.5, "1"])
def test_page_requires_positive_integer(page):
    with pytest.raises(ValidationError):
        SourceLocation(document_id="synthetic-doc", page=page)


def test_unavailable_evidence_is_not_invented():
    result = ExtractedField(
        raw_value=None, normalized_value=None, extraction_status="MISSING"
    )
    assert result.source is None
    assert SourceLocation(document_id="synthetic-doc").page is None


@pytest.mark.parametrize(
    "status,value",
    [
        ("CONFIRMED", "1"),
        ("UNKNOWN", "1"),
        ("EXTRACTED", None),
        ("MISSING", "0"),
        ("INVALID", "1"),
    ],
)
def test_inconsistent_status_is_rejected(status, value):
    with pytest.raises(ValidationError):
        ExtractedField.model_validate(field(value, status))


@pytest.mark.parametrize("name", A5_FIELDS)
def test_all_five_field_slots_are_required(payload_data, name):
    del payload_data[name]
    with pytest.raises(ValidationError):
        FormA5ExtractionPayload.model_validate(payload_data)


@pytest.mark.parametrize(
    "key",
    [
        "procurement_id",
        "vendor_id",
        "source_document_id",
        "review_status",
        "confirmation_status",
    ],
)
def test_extractor_cannot_supply_envelope_identity_or_confirmation(payload_data, key):
    payload_data[key] = "CONFIRMED" if "status" in key else "forged"
    with pytest.raises(ValidationError):
        FormA5ExtractionPayload.model_validate(payload_data)


def test_document_identity_mismatch_is_rejected(payload_data):
    payload_data["hpb"]["source"]["document_id"] = "other-doc"
    with pytest.raises(ValidationError, match="bound document"):
        candidate(FormA5ExtractionPayload.model_validate(payload_data))


@pytest.mark.parametrize("identity", ["", "  ", 12, True])
def test_invalid_source_identity(identity):
    with pytest.raises(ValidationError):
        SourceLocation(document_id=identity)


def test_fake_extractor_contract_is_local_and_provider_independent(payload_data):
    class FakeFormA5Extractor:
        async def extract(self, *, document_id: str, pdf_content: bytes):
            assert document_id == "synthetic-doc"
            assert pdf_content == b"synthetic test bytes; not a real PDF"
            return FormA5ExtractionPayload.model_validate(payload_data)

    extractor: FormA5Extractor = FakeFormA5Extractor()
    payload = asyncio.run(
        extractor.extract(
            document_id="synthetic-doc",
            pdf_content=b"synthetic test bytes; not a real PDF",
        )
    )
    result = candidate(payload)
    assert result.payload.hpb.normalized_value == "100.00"
    with pytest.raises(ValidationError):
        result.vendor_id = "changed"
