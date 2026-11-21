"""Translate application-confirmed snapshots without confirming candidates."""

from decimal import Decimal

from ..domain import (
    HEAValidationError,
    ProcurementPreferences,
    ReviewStatus,
    ValidatedFormA5,
    ValidationIssue,
)
from .extraction import FormA5Identity
from .review import (
    FormA5ReviewInput,
    FormA5ReviewSnapshot,
    ProcurementPreferenceInput,
    ProcurementPreferenceSnapshot,
)


def to_validated_form(snapshot: FormA5ReviewSnapshot) -> ValidatedFormA5:
    """Map trusted internal state; full financial validation remains in domain."""
    if not isinstance(snapshot, FormA5ReviewSnapshot):
        raise TypeError("Expected an internal FormA5ReviewSnapshot")
    if not isinstance(snapshot.identity, FormA5Identity) or not isinstance(
        snapshot.values, FormA5ReviewInput
    ):
        raise TypeError("Snapshot requires validated identity and review inputs")
    if snapshot.review_status is not ReviewStatus.CONFIRMED:
        raise HEAValidationError(
            (ValidationIssue("CONFIRMATION_REQUIRED", "review_status"),)
        )
    identity, values = snapshot.identity, snapshot.values
    return ValidatedFormA5(
        procurement_id=identity.procurement_id,
        vendor_id=identity.vendor_id,
        vendor_name=identity.vendor_name,
        source_document_id=identity.source_document_id,
        hpb=Decimal(values.hpb),
        hpj=Decimal(values.hpj),
        tkdn_barang=Decimal(values.tkdn_barang),
        tkdn_jasa=Decimal(values.tkdn_jasa),
        knb=Decimal(values.knb),
        review_status=snapshot.review_status,
    )


def to_procurement_preferences(
    snapshot: ProcurementPreferenceSnapshot,
) -> ProcurementPreferences:
    if not isinstance(snapshot, ProcurementPreferenceSnapshot):
        raise TypeError("Expected an internal ProcurementPreferenceSnapshot")
    if not isinstance(snapshot.values, ProcurementPreferenceInput):
        raise TypeError("Snapshot requires validated preference inputs")
    if snapshot.confirmation_status is not ReviewStatus.CONFIRMED:
        raise HEAValidationError(
            (ValidationIssue("CONFIRMATION_REQUIRED", "preferences"),)
        )
    return ProcurementPreferences(
        procurement_id=snapshot.procurement_id,
        preferensi_barang=Decimal(snapshot.values.preferensi_barang),
        preferensi_jasa=Decimal(snapshot.values.preferensi_jasa),
        confirmation_status=snapshot.confirmation_status,
    )
