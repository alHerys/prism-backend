"""Public value/intent commands; confirmation status is never caller input."""

from typing import Annotated

from pydantic import Field, StrictStr

from .extraction import ContractModel, Identity
from .review import FormA5ReviewInput, ProcurementPreferenceInput

Revision = Annotated[int, Field(strict=True, ge=1)]
PreferenceRevision = Annotated[int, Field(strict=True, ge=0)]


class DocumentSelection(ContractModel):
    document_id: Identity
    expected_revision: Revision


class CreateNamedResource(ContractModel):
    name: Identity


class SaveReviewCommand(ContractModel):
    expected_revision: Revision
    values: FormA5ReviewInput


class ConfirmReviewCommand(ContractModel):
    expected_revision: Revision
    verified_issue_ids: tuple[StrictStr, ...]


class SavePreferencesCommand(ContractModel):
    expected_revision: PreferenceRevision
    values: ProcurementPreferenceInput


class ConfirmPreferencesCommand(ContractModel):
    expected_revision: Revision


class EvaluateCommand(ContractModel):
    expected_preferences_revision: PreferenceRevision
    documents: Annotated[tuple[DocumentSelection, ...], Field(min_length=1)]
