import json
from dataclasses import FrozenInstanceError, replace
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.modules.hea.contracts.extraction import (
    FormA5ExtractionCandidate,
    FormA5ExtractionPayload,
    FormA5Identity,
)
from app.modules.hea.contracts.mapping import (
    to_procurement_preferences,
    to_validated_form,
)
from app.modules.hea.contracts.review import (
    FormA5ReviewInput,
    FormA5ReviewSnapshot,
    ProcurementPreferenceInput,
    ProcurementPreferenceSnapshot,
)
from app.modules.hea.domain import HEAValidationError, ReviewStatus, calculate_vendor


@pytest.fixture
def review_values():
    return FormA5ReviewInput(
        hpb="120.00", hpj="210", tkdn_barang="0.5", tkdn_jasa="0.5", knb="7"
    )


@pytest.fixture
def form_snapshot(review_values):
    return FormA5ReviewSnapshot(
        identity=FormA5Identity(
            procurement_id="synthetic-proc",
            vendor_id="synthetic-vendor",
            vendor_name="Synthetic Vendor",
            source_document_id="synthetic-doc",
        ),
        values=review_values,
        review_status=ReviewStatus.CONFIRMED,
    )


@pytest.fixture
def preference_snapshot():
    return ProcurementPreferenceSnapshot(
        procurement_id="synthetic-proc",
        values=ProcurementPreferenceInput(
            preferensi_barang="0.4", preferensi_jasa="0.1"
        ),
        confirmation_status=ReviewStatus.CONFIRMED,
    )


def test_review_input_roundtrip_preserves_strings_without_status(review_values):
    wire = review_values.model_dump_json()
    assert FormA5ReviewInput.model_validate_json(wire) == review_values
    assert json.loads(wire)["hpb"] == "120.00"
    assert "review_status" not in json.loads(wire)


def test_shareable_example_is_a_candidate_only():
    example = Path(__file__).resolve().parents[1] / "examples/form_a5_payload.json"
    payload = FormA5ExtractionPayload.model_validate_json(example.read_text())
    assert payload.hpb.normalized_value == "120.00"
    assert payload.tkdn_barang.normalized_value == "0.5"
    with pytest.raises(TypeError):
        to_validated_form(payload)


@pytest.mark.parametrize(
    "schema,data",
    [
        (
            FormA5ReviewInput,
            dict(hpb="1", hpj="2", tkdn_barang="0", tkdn_jasa="0", knb="0"),
        ),
        (
            ProcurementPreferenceInput,
            dict(preferensi_barang="0.25", preferensi_jasa="0.075"),
        ),
    ],
)
@pytest.mark.parametrize(
    "key",
    [
        "review_status",
        "confirmation_status",
        "procurement_id",
        "vendor_id",
        "source_document_id",
    ],
)
def test_caller_cannot_assign_status_or_bound_identity(schema, data, key):
    with pytest.raises(ValidationError):
        schema.model_validate({**data, key: "CONFIRMED"})


@pytest.mark.parametrize(
    "value", [True, 0.25, 1, None, "NaN", "Infinity", "1e9999999999999999999999999"]
)
@pytest.mark.parametrize(
    "schema,field,other",
    [
        (
            FormA5ReviewInput,
            "hpb",
            dict(hpj="0", tkdn_barang="0", tkdn_jasa="0", knb="0"),
        ),
        (ProcurementPreferenceInput, "preferensi_barang", dict(preferensi_jasa="0")),
    ],
)
def test_review_numeric_boundary_is_strict(schema, field, other, value):
    with pytest.raises(ValidationError):
        schema.model_validate_json(json.dumps({field: value, **other}))


def test_preferences_have_no_defaults():
    for data in ({}, {"preferensi_barang": "0.25"}, {"preferensi_jasa": "0.075"}):
        with pytest.raises(ValidationError):
            ProcurementPreferenceInput.model_validate(data)


def test_mapper_preserves_inputs_and_source_then_domain_calculates(
    form_snapshot, preference_snapshot
):
    form = to_validated_form(form_snapshot)
    preferences = to_procurement_preferences(preference_snapshot)
    assert form.procurement_id == preferences.procurement_id == "synthetic-proc"
    assert form.vendor_id == "synthetic-vendor"
    assert form.vendor_name == "Synthetic Vendor"
    assert form.source_document_id == "synthetic-doc"
    for key, value in form_snapshot.values.model_dump().items():
        assert getattr(form, key) == Decimal(value)
    assert preferences.preferensi_barang == Decimal("0.4")
    assert preferences.preferensi_jasa == Decimal("0.1")
    assert calculate_vendor(form, preferences).hea == Decimal("307")


@pytest.mark.parametrize("status", [ReviewStatus.REVIEW_REQUIRED, "CONFIRMED", None])
def test_mappers_require_internal_confirmed_state(
    form_snapshot, preference_snapshot, status
):
    with pytest.raises(HEAValidationError) as form_error:
        to_validated_form(replace(form_snapshot, review_status=status))
    with pytest.raises(HEAValidationError) as preference_error:
        to_procurement_preferences(
            replace(preference_snapshot, confirmation_status=status)
        )
    assert form_error.value.issues[0].code == "CONFIRMATION_REQUIRED"
    assert preference_error.value.issues[0].code == "CONFIRMATION_REQUIRED"


def test_candidates_and_caller_inputs_cannot_enter_mapper(review_values):
    missing = dict(raw_value=None, normalized_value=None, extraction_status="MISSING")
    candidate = FormA5ExtractionCandidate(
        procurement_id="synthetic-proc",
        vendor_id="synthetic-vendor",
        vendor_name="Synthetic Vendor",
        source_document_id="synthetic-doc",
        payload={key: missing for key in review_values.model_dump()},
    )
    for value in (
        candidate,
        candidate.payload,
        review_values,
        review_values.model_dump(),
    ):
        with pytest.raises(TypeError):
            to_validated_form(value)
    with pytest.raises(TypeError):
        to_procurement_preferences(
            ProcurementPreferenceInput(preferensi_barang="0", preferensi_jasa="0")
        )


def test_snapshot_does_not_accept_raw_dict_as_review_input(
    form_snapshot, preference_snapshot
):
    with pytest.raises(TypeError):
        to_validated_form(
            replace(form_snapshot, values=form_snapshot.values.model_dump())
        )
    with pytest.raises(TypeError):
        to_procurement_preferences(
            replace(
                preference_snapshot,
                values={"preferensi_barang": "0", "preferensi_jasa": "0"},
            )
        )


def test_domain_is_authority_for_business_validity(form_snapshot, preference_snapshot):
    negative = form_snapshot.values.model_copy(update={"hpb": "-1"})
    form = to_validated_form(replace(form_snapshot, values=negative))
    with pytest.raises(HEAValidationError) as exc:
        calculate_vendor(form, to_procurement_preferences(preference_snapshot))
    assert exc.value.issues[0].code == "NEGATIVE_AMOUNT_PROVISIONAL"
    excessive = ProcurementPreferenceInput(preferensi_barang="1.1", preferensi_jasa="0")
    preferences = to_procurement_preferences(
        replace(preference_snapshot, values=excessive)
    )
    with pytest.raises(HEAValidationError) as exc:
        calculate_vendor(to_validated_form(form_snapshot), preferences)
    assert exc.value.issues[0].code == "RATIO_OUT_OF_RANGE"


def test_snapshots_and_review_values_are_immutable(form_snapshot, preference_snapshot):
    with pytest.raises(FrozenInstanceError):
        form_snapshot.review_status = ReviewStatus.REVIEW_REQUIRED
    with pytest.raises(FrozenInstanceError):
        preference_snapshot.confirmation_status = ReviewStatus.REVIEW_REQUIRED
    with pytest.raises(ValidationError):
        form_snapshot.values.hpb = "0"
