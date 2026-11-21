from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from decimal import Decimal
from uuid import UUID

import pytest

from app.modules.hea.application.models import HEAApplicationError
from app.modules.hea.application.service import _form_values
from app.modules.hea.contracts.extraction import SourceLocation
from app.modules.hea.contracts.review import FormA5ReviewInput
from app.modules.hea.domain import (
    HEAValidationError,
    ProcurementPreferences,
    ReviewStatus,
    calculate_vendor,
    validate_form_values,
    validate_preference_values,
)


def test_identity_is_generated_and_candidate_is_not_confirmed(registered):
    service, procurement, vendor, document, record = registered
    for value in (
        procurement.procurement_id,
        vendor.vendor_id,
        document.source_document_id,
    ):
        assert UUID(value).version == 4
    assert record.candidate.vendor_name == vendor.name
    assert record.review_status is ReviewStatus.REVIEW_REQUIRED
    assert record.revision == 1
    assert record.values.hpb == "120.00"
    assert record.history[0].created_at.utcoffset().total_seconds() == 0
    with pytest.raises(FrozenInstanceError):
        record.revision = 2
    assert (
        service.get_review(procurement.procurement_id, document.source_document_id)
        is record
    )


@pytest.mark.parametrize("status", ["MISSING", "INVALID"])
def test_unreadable_remains_null(hea_setup, payload_factory, status):
    service, p, _, d = hea_setup
    record = service.register_candidate(
        p.procurement_id,
        d.source_document_id,
        payload_factory(
            d.source_document_id,
            knb={"normalized_value": None, "extraction_status": status},
        ),
    )
    assert record.values.knb is None
    assert record.candidate.payload.knb.raw_value == "7"
    assert [(i.code, i.field) for i in service.review_value_issues(record)] == [
        ("REQUIRED_FIELD_MISSING", "knb")
    ]


def test_ambiguity_vendor_and_subtotal_notices_preserve_source(
    hea_setup, payload_factory
):
    service, p, _, d = hea_setup
    source = SourceLocation(document_id=d.source_document_id, page=2)
    record = service.register_candidate(
        p.procurement_id,
        d.source_document_id,
        payload_factory(
            d.source_document_id,
            hpb={"extraction_status": "AMBIGUOUS"},
            detected_vendor_name="Other vendor",
        ),
        subtotal_sources=(source, None),
    )
    assert [n.code for n in record.notices] == [
        "AMBIGUOUS_FIELD",
        "VENDOR_NAME_REVIEW_REQUIRED",
        "SUBTOTAL_MISMATCH",
        "SUBTOTAL_MISMATCH",
    ]
    assert record.values.hpb == "120.00"
    assert record.notices[2].source == source
    assert record.notices[3].source is None
    assert len({n.issue_id for n in record.notices}) == 4


def test_name_comparison_only_trim_casefold(hea_setup, payload_factory):
    service, p, _, d = hea_setup
    record = service.register_candidate(
        p.procurement_id,
        d.source_document_id,
        payload_factory(
            d.source_document_id, detected_vendor_name="  SYNTHETIC VENDOR  "
        ),
    )
    assert record.notices == ()


def test_provenance_failure_does_not_register(hea_setup, payload_factory):
    service, p, _, d = hea_setup
    with pytest.raises(HEAApplicationError, match="CANDIDATE_PROVENANCE_INVALID"):
        service.register_candidate(
            p.procurement_id, d.source_document_id, payload_factory("other-doc")
        )
    with pytest.raises(HEAApplicationError, match="RESOURCE_NOT_FOUND"):
        service.get_review(p.procurement_id, d.source_document_id)
    record = service.register_candidate(
        p.procurement_id, d.source_document_id, payload_factory(d.source_document_id)
    )
    with pytest.raises(HEAApplicationError, match="CANDIDATE_ALREADY_REGISTERED"):
        service.register_candidate(
            p.procurement_id,
            d.source_document_id,
            payload_factory(d.source_document_id),
        )
    assert service.get_review(p.procurement_id, d.source_document_id) is record


def test_foreign_subtotal_source_does_not_register(hea_setup, payload_factory):
    service, p, _, d = hea_setup
    with pytest.raises(HEAApplicationError, match="CANDIDATE_PROVENANCE_INVALID"):
        service.register_candidate(
            p.procurement_id,
            d.source_document_id,
            payload_factory(d.source_document_id),
            subtotal_sources=(SourceLocation(document_id="foreign"),),
        )
    assert service.repository.get_review(d.source_document_id) is None


def test_cross_procurement_is_not_found(registered):
    service, p, vendor, d, record = registered
    other = service.create_procurement("Other")
    for operation in (
        lambda: service.allocate_document(other.procurement_id, vendor.vendor_id),
        lambda: service.get_review(other.procurement_id, d.source_document_id),
    ):
        with pytest.raises(HEAApplicationError, match="RESOURCE_NOT_FOUND"):
            operation()
    assert service.get_review(p.procurement_id, d.source_document_id) is record


def test_multiple_documents_can_be_allocated(hea_setup):
    service, p, v, d = hea_setup
    another = service.allocate_document(p.procurement_id, v.vendor_id)
    assert another.source_document_id != d.source_document_id
    assert another.vendor_id == d.vendor_id


def test_corrections_and_textual_revisions(registered):
    service, p, _, d, original = registered
    values = FormA5ReviewInput(
        **{**original.values.model_dump(), "hpb": "120.0", "knb": "0"}
    )
    updated = service.save_review(p.procurement_id, d.source_document_id, 1, values)
    assert updated.revision == 2
    assert updated.candidate is original.candidate
    assert updated.history[0] is original.history[0]
    assert [(c.field, c.before, c.after) for c in updated.history[1].corrections] == [
        ("hpb", "120.00", "120.0"),
        ("knb", "7", "0"),
    ]
    assert original.values.knb == "7"
    assert (
        service.save_review(p.procurement_id, d.source_document_id, 2, values)
        is updated
    )
    with pytest.raises(HEAApplicationError, match="REVIEW_REVISION_CONFLICT"):
        service.save_review(p.procurement_id, d.source_document_id, 1, values)
    assert service.get_review(p.procurement_id, d.source_document_id) is updated


@pytest.mark.parametrize(
    "field,value", [("hpb", "-1"), ("tkdn_barang", "1.01"), ("tkdn_jasa", "-0.01")]
)
def test_domain_invalid_save_does_not_change_state(registered, field, value):
    service, p, _, d, original = registered
    values = FormA5ReviewInput(**{**original.values.model_dump(), field: value})
    with pytest.raises(HEAValidationError):
        service.save_review(p.procurement_id, d.source_document_id, 1, values)
    assert service.get_review(p.procurement_id, d.source_document_id) is original


def test_atomic_revision_check_allows_only_one_edit(registered):
    service, p, _, d, record = registered

    def edit(knb):
        values = FormA5ReviewInput(**{**record.values.model_dump(), "knb": knb})
        try:
            return service.save_review(
                p.procurement_id, d.source_document_id, 1, values
            ).revision
        except HEAApplicationError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(edit, ["8", "9"]))
    assert sorted(str(r) for r in results) == ["2", "REVIEW_REVISION_CONFLICT"]
    assert len(service.get_review(p.procurement_id, d.source_document_id).history) == 2


def test_value_validator_does_not_allow_unconfirmed_calculation(registered):
    _, _, _, _, record = registered
    form = _form_values(record.candidate, record.values)
    prefs = ProcurementPreferences(
        form.procurement_id, Decimal("0"), Decimal("0"), ReviewStatus.REVIEW_REQUIRED
    )
    validate_form_values(form)
    validate_preference_values(prefs)
    assert form.review_status is ReviewStatus.REVIEW_REQUIRED
    with pytest.raises(HEAValidationError, match="CONFIRMATION_REQUIRED"):
        calculate_vendor(form, prefs)


@pytest.mark.parametrize(
    "value", [None, Decimal("-1"), Decimal("1.01"), Decimal("NaN"), True]
)
def test_preference_value_validator_rejects_existing_invalid_cases(value):
    prefs = ProcurementPreferences(
        "p", value, Decimal("0"), ReviewStatus.REVIEW_REQUIRED
    )
    with pytest.raises(HEAValidationError):
        validate_preference_values(prefs)


def test_form_value_validator_includes_identity(registered):
    _, _, _, _, record = registered
    form = replace(_form_values(record.candidate, record.values), source_document_id="")
    with pytest.raises(HEAValidationError, match="REQUIRED_IDENTITY"):
        validate_form_values(form)
