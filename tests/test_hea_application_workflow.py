from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.modules.hea.application.models import HEAApplicationError
from app.modules.hea.contracts.commands import (
    ConfirmReviewCommand,
    EvaluateCommand,
    SavePreferencesCommand,
    SaveReviewCommand,
)
from app.modules.hea.contracts.review import (
    FormA5ReviewInput,
    ProcurementPreferenceInput,
)
from app.modules.hea.domain import EvaluationStatus, HEAValidationError, ReviewStatus


def prefs(service, p, barang="0.4", jasa="0.1"):
    service.save_preferences(
        p.procurement_id,
        0,
        ProcurementPreferenceInput(preferensi_barang=barang, preferensi_jasa=jasa),
    )
    return service.confirm_preferences(p.procurement_id, 1)


def command(d, revision=1, preference_revision=1):
    return EvaluateCommand(
        expected_preferences_revision=preference_revision,
        documents=[
            {"document_id": d.source_document_id, "expected_revision": revision}
        ],
    )


def test_confirmation_is_explicit_idempotent_and_bound_to_revision(registered):
    service, p, _, d, original = registered
    confirmed = service.confirm_review(p.procurement_id, d.source_document_id, 1, ())
    assert confirmed.review_status is ReviewStatus.CONFIRMED
    assert original.review_status is ReviewStatus.REVIEW_REQUIRED
    assert len(confirmed.confirmations) == 1
    assert (
        service.confirm_review(p.procurement_id, d.source_document_id, 1, ())
        is confirmed
    )
    same_values = FormA5ReviewInput(**confirmed.values.model_dump())
    assert (
        service.save_review(p.procurement_id, d.source_document_id, 1, same_values)
        is confirmed
    )
    new_values = same_values.model_copy(update={"knb": "8"})
    changed = service.save_review(p.procurement_id, d.source_document_id, 1, new_values)
    assert changed.review_status is ReviewStatus.REVIEW_REQUIRED
    assert changed.confirmations == confirmed.confirmations
    assert changed.verified_issue_ids == ()
    with pytest.raises(HEAApplicationError, match="REVIEW_REVISION_CONFLICT"):
        service.confirm_review(p.procurement_id, d.source_document_id, 1, ())
    again = service.confirm_review(p.procurement_id, d.source_document_id, 2, ())
    assert [c.revision for c in again.confirmations] == [1, 2]


def test_all_known_notices_must_be_verified(hea_setup, payload_factory):
    service, p, _, d = hea_setup
    record = service.register_candidate(
        p.procurement_id,
        d.source_document_id,
        payload_factory(d.source_document_id, hpb={"extraction_status": "AMBIGUOUS"}),
        subtotal_sources=(None,),
    )
    issue_ids = tuple(n.issue_id for n in record.notices)
    for supplied, code in [
        ((), "REVIEW_VERIFICATION_REQUIRED"),
        (issue_ids[:1], "REVIEW_VERIFICATION_REQUIRED"),
        (("foreign",), "REVIEW_ACKNOWLEDGEMENT_INVALID"),
        ((issue_ids[0], issue_ids[0]), "REVIEW_ACKNOWLEDGEMENT_INVALID"),
    ]:
        with pytest.raises(HEAApplicationError, match=code):
            service.confirm_review(p.procurement_id, d.source_document_id, 1, supplied)
        assert service.get_review(p.procurement_id, d.source_document_id) is record
    confirmed = service.confirm_review(
        p.procurement_id, d.source_document_id, 1, tuple(reversed(issue_ids))
    )
    assert confirmed.verified_issue_ids == issue_ids
    changed = service.save_review(
        p.procurement_id,
        d.source_document_id,
        1,
        FormA5ReviewInput(**{**record.values.model_dump(), "knb": "8"}),
    )
    assert changed.verified_issue_ids == ()
    with pytest.raises(HEAApplicationError, match="REVIEW_VERIFICATION_REQUIRED"):
        service.confirm_review(p.procurement_id, d.source_document_id, 2, ())


@pytest.mark.parametrize(
    "field,changes",
    [
        ("knb", {"normalized_value": None, "extraction_status": "MISSING"}),
        ("hpb", {"normalized_value": "-1"}),
        ("tkdn_barang", {"normalized_value": "1.1"}),
    ],
)
def test_acknowledgement_cannot_bypass_invalid_values(
    hea_setup, payload_factory, field, changes
):
    service, p, _, d = hea_setup
    record = service.register_candidate(
        p.procurement_id,
        d.source_document_id,
        payload_factory(d.source_document_id, **{field: changes}),
        subtotal_sources=(None,),
    )
    with pytest.raises(HEAValidationError):
        service.confirm_review(
            p.procurement_id,
            d.source_document_id,
            1,
            tuple(n.issue_id for n in record.notices),
        )
    assert service.get_review(p.procurement_id, d.source_document_id) is record


def test_correct_missing_before_confirmation(hea_setup, payload_factory):
    service, p, _, d = hea_setup
    record = service.register_candidate(
        p.procurement_id,
        d.source_document_id,
        payload_factory(
            d.source_document_id,
            knb={"normalized_value": None, "extraction_status": "INVALID"},
        ),
    )
    service.save_review(
        p.procurement_id,
        d.source_document_id,
        1,
        FormA5ReviewInput(**{**record.values.model_dump(), "knb": "0"}),
    )
    confirmed = service.confirm_review(p.procurement_id, d.source_document_id, 2, ())
    assert confirmed.values.knb == "0"
    assert confirmed.candidate.payload.knb.normalized_value is None


def test_preferences_zero_noop_change_and_stale_revision(registered):
    service, p, _, d, _ = registered
    empty = service.get_preferences(p.procurement_id)
    assert empty.revision == 0 and empty.values is None
    zero = prefs(service, p, "0", "0")
    assert zero.confirmation_status is ReviewStatus.CONFIRMED
    assert service.confirm_preferences(p.procurement_id, 1) is zero
    assert service.save_preferences(p.procurement_id, 1, zero.values) is zero
    doc = service.confirm_review(p.procurement_id, d.source_document_id, 1, ())
    changed = service.save_preferences(
        p.procurement_id,
        1,
        ProcurementPreferenceInput(preferensi_barang="0.00", preferensi_jasa="0"),
    )
    assert changed.revision == 2
    assert changed.confirmation_status is ReviewStatus.REVIEW_REQUIRED
    assert service.get_review(p.procurement_id, d.source_document_id) is doc
    assert zero.values.preferensi_barang == "0"
    with pytest.raises(HEAApplicationError, match="REVIEW_REVISION_CONFLICT"):
        service.confirm_preferences(p.procurement_id, 1)


@pytest.mark.parametrize("barang,jasa", [("-0.1", "0"), ("0", "1.01")])
def test_invalid_preferences_do_not_save(hea_setup, barang, jasa):
    service, p, _, _ = hea_setup
    with pytest.raises(HEAValidationError):
        service.save_preferences(
            p.procurement_id,
            0,
            ProcurementPreferenceInput(preferensi_barang=barang, preferensi_jasa=jasa),
        )
    assert service.get_preferences(p.procurement_id).revision == 0


def test_preferences_required_before_evaluation(registered):
    service, p, _, d, _ = registered
    with pytest.raises(HEAApplicationError, match="PREFERENCES_REQUIRED"):
        service.evaluate(p.procurement_id, command(d, preference_revision=0))
    service.save_preferences(
        p.procurement_id,
        0,
        ProcurementPreferenceInput(preferensi_barang="0.4", preferensi_jasa="0.1"),
    )
    with pytest.raises(HEAApplicationError, match="PREFERENCE_CONFIRMATION_REQUIRED"):
        service.evaluate(p.procurement_id, command(d))
    assert service.repository.evaluations(p.procurement_id) == ()


def test_no_candidate_is_mapped_or_calculated(registered, monkeypatch):
    service, p, _, d, _ = registered
    prefs(service, p)

    def forbidden(*args, **kwargs):
        pytest.fail("Unconfirmed candidate reached mapper")

    monkeypatch.setattr(
        "app.modules.hea.application.service.to_validated_form", forbidden
    )
    result = service.evaluate(p.procurement_id, command(d)).result
    assert result.status is EvaluationStatus.NO_VALID_VENDORS
    assert result.leaderboard == ()
    assert result.excluded_vendors[0].issues[0].code == "CONFIRMATION_REQUIRED"


def test_complete_and_immutable_old_evaluation(registered):
    service, p, _, d, record = registered
    prefs(service, p)
    confirmed = service.confirm_review(p.procurement_id, d.source_document_id, 1, ())
    first = service.evaluate(p.procurement_id, command(d))
    calculation = first.result.leaderboard[0].calculation
    assert first.result.status is EvaluationStatus.COMPLETE
    assert calculation.hea == Decimal("307")
    assert first.reviews[0] is confirmed
    assert first.preference_revision == 1
    service.save_review(
        p.procurement_id,
        d.source_document_id,
        1,
        FormA5ReviewInput(**{**record.values.model_dump(), "knb": "8"}),
    )
    service.confirm_review(p.procurement_id, d.source_document_id, 2, ())
    service.save_preferences(
        p.procurement_id,
        1,
        ProcurementPreferenceInput(preferensi_barang="0", preferensi_jasa="0"),
    )
    service.confirm_preferences(p.procurement_id, 2)
    second = service.evaluate(
        p.procurement_id, command(d, revision=2, preference_revision=2)
    )
    assert second.result.leaderboard[0].calculation.hea == Decimal("338")
    assert first.result.evaluation_id != second.result.evaluation_id
    assert service.get_evaluation(p.procurement_id, first.result.evaluation_id) is first
    assert first.result.leaderboard[0].calculation.hea == Decimal("307")
    assert first.reviews[0].values.knb == "7"
    assert (
        service.get_review(p.procurement_id, d.source_document_id).review_status
        is ReviewStatus.CONFIRMED
    )


def test_partial_result_and_explicit_document_choice(registered, payload_factory):
    service, p, vendor, d, _ = registered
    prefs(service, p)
    service.confirm_review(p.procurement_id, d.source_document_id, 1, ())
    # A newer unconfirmed document does not replace the explicit selection.
    alternate = service.allocate_document(p.procurement_id, vendor.vendor_id)
    service.register_candidate(
        p.procurement_id,
        alternate.source_document_id,
        payload_factory(alternate.source_document_id, knb={"normalized_value": "999"}),
    )
    other_vendor = service.create_vendor(p.procurement_id, "Other vendor")
    other_doc = service.allocate_document(p.procurement_id, other_vendor.vendor_id)
    service.register_candidate(
        p.procurement_id,
        other_doc.source_document_id,
        payload_factory(other_doc.source_document_id),
    )
    selected = EvaluateCommand(
        expected_preferences_revision=1,
        documents=[
            {"document_id": other_doc.source_document_id, "expected_revision": 1},
            {"document_id": d.source_document_id, "expected_revision": 1},
        ],
    )
    result = service.evaluate(p.procurement_id, selected).result
    assert result.status is EvaluationStatus.PARTIAL
    assert result.excluded_vendors[0].vendor_id == other_vendor.vendor_id
    assert result.leaderboard[0].calculation.hea == Decimal("307")
    assert result.leaderboard[0].rank == 1


@pytest.mark.parametrize("duplicate", ["document", "vendor"])
def test_duplicate_selections_are_rejected(registered, payload_factory, duplicate):
    service, p, vendor, d, _ = registered
    prefs(service, p)
    second = (
        d
        if duplicate == "document"
        else service.allocate_document(p.procurement_id, vendor.vendor_id)
    )
    if duplicate == "vendor":
        service.register_candidate(
            p.procurement_id,
            second.source_document_id,
            payload_factory(second.source_document_id),
        )
    selected = EvaluateCommand(
        expected_preferences_revision=1,
        documents=[
            {"document_id": doc.source_document_id, "expected_revision": 1}
            for doc in (d, second)
        ],
    )
    with pytest.raises(
        HEAApplicationError, match="DOCUMENT_SELECTION_INVALID|DUPLICATE_VENDOR"
    ):
        service.evaluate(p.procurement_id, selected)
    assert service.repository.evaluations(p.procurement_id) == ()


@pytest.mark.parametrize("which", ["document", "preferences"])
def test_stale_evaluation_does_not_create_result(registered, which):
    service, p, _, d, _ = registered
    prefs(service, p)
    cmd = command(
        d,
        revision=2 if which == "document" else 1,
        preference_revision=2 if which == "preferences" else 1,
    )
    with pytest.raises(HEAApplicationError, match="REVIEW_REVISION_CONFLICT"):
        service.evaluate(p.procurement_id, cmd)
    assert service.repository.evaluations(p.procurement_id) == ()


def test_cross_procurement_selection_and_result_lookup(registered):
    service, p, _, d, _ = registered
    other = service.create_procurement("Other")
    prefs(service, p)
    snapshot = service.evaluate(p.procurement_id, command(d))
    for operation in (
        lambda: service.evaluate(other.procurement_id, command(d)),
        lambda: service.get_evaluation(
            other.procurement_id, snapshot.result.evaluation_id
        ),
    ):
        with pytest.raises(HEAApplicationError, match="RESOURCE_NOT_FOUND"):
            operation()


def test_numeric_capacity_failure_is_explicit_exclusion(registered):
    service, p, _, d, record = registered
    prefs(service, p)
    service.save_review(
        p.procurement_id,
        d.source_document_id,
        1,
        FormA5ReviewInput(**{**record.values.model_dump(), "hpb": "1e1000000"}),
    )
    service.confirm_review(p.procurement_id, d.source_document_id, 2, ())
    result = service.evaluate(p.procurement_id, command(d, revision=2)).result
    assert result.status is EvaluationStatus.NO_VALID_VENDORS
    assert result.excluded_vendors[0].issues[0].code == "NUMERIC_CAPACITY_EXCEEDED"


@pytest.mark.parametrize(
    "schema,payload",
    [
        (SaveReviewCommand, {"expected_revision": True, "values": {}}),
        (SavePreferencesCommand, {"expected_revision": -1, "values": {}}),
        (
            ConfirmReviewCommand,
            {
                "expected_revision": 1,
                "verified_issue_ids": [],
                "review_status": "CONFIRMED",
            },
        ),
        (EvaluateCommand, {"expected_preferences_revision": 1, "documents": []}),
        (
            EvaluateCommand,
            {
                "expected_preferences_revision": True,
                "documents": [{"document_id": "d", "expected_revision": 1}],
            },
        ),
    ],
)
def test_command_schema_rejects_invalid_or_authoritative_fields(schema, payload):
    with pytest.raises(ValidationError):
        schema.model_validate(payload)
