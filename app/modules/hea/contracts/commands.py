"""Public value/intent commands; confirmation status is never caller input."""

from typing import Annotated

from pydantic import BeforeValidator, Field, StrictStr

from app.core.command_limits import bounded_items, wire_money, wire_name

from .extraction import ContractModel, DecimalString, Identity
from .review import FormA5ReviewInput, ProcurementPreferenceInput

Revision = Annotated[int, Field(strict=True, ge=1)]
PreferenceRevision = Annotated[int, Field(strict=True, ge=0)]
CommandMoney = Annotated[
    DecimalString, Field(max_length=1024), BeforeValidator(wire_money)
]
CommandName = Annotated[Identity, Field(max_length=256), BeforeValidator(wire_name)]


class CommandFormA5ReviewInput(FormA5ReviewInput):
    """API-only bounded wrapper; shared extraction/review contracts are unchanged."""

    hpb: CommandMoney
    hpj: CommandMoney
    tkdn_barang: CommandMoney
    tkdn_jasa: CommandMoney
    knb: CommandMoney


class CommandPreferenceInput(ProcurementPreferenceInput):
    preferensi_barang: CommandMoney
    preferensi_jasa: CommandMoney


class DocumentSelection(ContractModel):
    document_id: Identity
    expected_revision: Revision


class CreateNamedResource(ContractModel):
    name: CommandName


class SaveReviewCommand(ContractModel):
    expected_revision: Revision
    values: CommandFormA5ReviewInput


class ConfirmReviewCommand(ContractModel):
    expected_revision: Revision
    verified_issue_ids: Annotated[
        tuple[StrictStr, ...], Field(max_length=100_000), bounded_items(100_000)
    ]


class SavePreferencesCommand(ContractModel):
    expected_revision: PreferenceRevision
    values: CommandPreferenceInput


class ConfirmPreferencesCommand(ContractModel):
    expected_revision: Revision


class EvaluateCommand(ContractModel):
    expected_preferences_revision: PreferenceRevision
    documents: Annotated[
        tuple[DocumentSelection, ...],
        Field(min_length=1, max_length=20_000),
        bounded_items(20_000),
    ]
