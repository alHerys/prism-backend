"""Bounded intent commands; statuses, identities and evidence are server-owned."""

from typing import Annotated

from pydantic import BeforeValidator, Field, StringConstraints

from app.modules.hea.contracts.extraction import ContractModel, DecimalString

from ..domain.models import Category

Identifier = Annotated[
    str, StringConstraints(strict=True, min_length=1, max_length=128)
]


def wire_money(value):
    if not isinstance(value, str) or len(value) > 1024:
        raise ValueError("Expected a bounded decimal string")
    return value


def bounded_items(limit):
    def validate(value):
        if not isinstance(value, (list, tuple)) or len(value) > limit:
            raise ValueError("Command array exceeds its technical capacity")
        return value

    return BeforeValidator(validate)


Money = Annotated[DecimalString, Field(max_length=1024), BeforeValidator(wire_money)]
Revision = Annotated[int, Field(strict=True, ge=1)]


class CreateSession(ContractModel):
    vendor_id: Identifier
    oe_document_id: Identifier
    bid_document_id: Identifier


class SourceSelection(ContractModel):
    oe_document_id: Identifier
    bid_document_id: Identifier
    oe_group_id: Identifier
    bid_group_id: Identifier


class SelectSources(SourceSelection):
    expected_revision: Revision


class PairValues(ContractModel):
    oe_unit_price: Money | None
    bid_unit_price: Money | None


class ReviewedPair(ContractModel):
    pair_id: Identifier | None = None
    oe_component_id: Identifier
    bid_component_id: Identifier
    category: Category
    values: PairValues


class SaveReview(ContractModel):
    expected_revision: Revision
    pairs: Annotated[
        tuple[ReviewedPair, ...], Field(max_length=20_000), bounded_items(20_000)
    ]


class ConfirmReview(ContractModel):
    expected_revision: Revision
    selection: SourceSelection
    pair_ids: Annotated[
        tuple[Identifier, ...], Field(max_length=20_000), bounded_items(20_000)
    ]
    verified_issue_ids: Annotated[
        tuple[Identifier, ...], Field(max_length=100_000), bounded_items(100_000)
    ]


class Evaluate(ContractModel):
    expected_revision: Revision
