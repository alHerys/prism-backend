"""Caller inputs contain values only, never authoritative review status."""

from dataclasses import dataclass

from ..domain import ReviewStatus
from .extraction import ContractModel, DecimalString, FormA5Identity


class FormA5ReviewInput(ContractModel):
    hpb: DecimalString
    hpj: DecimalString
    tkdn_barang: DecimalString
    tkdn_jasa: DecimalString
    knb: DecimalString


class ProcurementPreferenceInput(ContractModel):
    preferensi_barang: DecimalString
    preferensi_jasa: DecimalString


@dataclass(frozen=True, slots=True)
class FormA5ReviewSnapshot:
    """Internal application record, not a request body or confirmation command.

    Constructing this object does not prove evaluator confirmation. Package 4B
    must obtain its status from the application's reviewed record, not the caller.
    """

    identity: FormA5Identity
    values: FormA5ReviewInput
    review_status: ReviewStatus


@dataclass(frozen=True, slots=True)
class ProcurementPreferenceSnapshot:
    """Internal application record; not a public schema for setting status."""

    procurement_id: str
    values: ProcurementPreferenceInput
    confirmation_status: ReviewStatus
