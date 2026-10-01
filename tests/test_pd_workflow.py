"""Actual synthetic workbook parsing plus explicit simulated review commands."""

from dataclasses import FrozenInstanceError

import pytest
from test_xlsx_candidates import cell, fixture, item

from app.core.config import Settings
from app.core.document_owners import HEAOwnerDirectory
from app.main import create_app
from app.modules.documents.contracts import DocumentRole
from app.modules.price_deviation.application.models import PDError
from app.modules.price_deviation.application.service import PDService
from app.modules.price_deviation.contracts.commands import (
    ConfirmReview,
    CreateSession,
    SaveReview,
    SelectSources,
)
from app.modules.price_deviation.infrastructure.matching import (
    ConservativeComponentMatcher,
)
from app.modules.price_deviation.infrastructure.memory import InMemoryPDRepository
from app.modules.price_deviation.infrastructure.xlsx_parser import (
    DeterministicWorkbookParser,
)

MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture
def workflow(tmp_path):
    app = create_app(Settings(_env_file=None, upload_root=tmp_path / "runtime"))
    hea, documents = app.state.hea_service, app.state.document_service
    p = hea.create_procurement("Independent synthetic procurement")
    v = hea.create_vendor(p.procurement_id, "Independent synthetic vendor")
    pd = PDService(
        InMemoryPDRepository(),
        documents,
        HEAOwnerDirectory(hea),
        DeterministicWorkbookParser(),
        ConservativeComponentMatcher(),
    )

    def upload(role, price="100", **kwargs):
        return documents.upload(
            procurement_id=p.procurement_id,
            vendor_id=v.vendor_id if role == DocumentRole.VENDOR_BID else None,
            role=role,
            filename="synthetic.xlsx",
            content_type=MIME,
            content=fixture(
                item(
                    price=price,
                    price_xml=kwargs.pop(
                        "price_xml", cell("F5", raw=price) + cell("G5", raw="50")
                    ),
                    **kwargs,
                )
            ),
        )

    oe, bid = upload(DocumentRole.OE), upload(DocumentRole.VENDOR_BID, "110")
    record = pd.create(
        p.procurement_id,
        CreateSession(
            vendor_id=v.vendor_id,
            oe_document_id=oe.document_id,
            bid_document_id=bid.document_id,
        ),
    )
    return pd, p.procurement_id, record, upload, documents


def selected(pd, p, record):
    return pd.select(
        p,
        record.session_id,
        SelectSources(
            expected_revision=record.revision,
            oe_document_id=record.runs[0].document_id,
            bid_document_id=record.runs[1].document_id,
            oe_group_id=record.runs[0].candidates.groups[0].group_id,
            bid_group_id=record.runs[1].candidates.groups[0].group_id,
        ),
    )


def review_body(record):
    pairs = []
    for oe, bid in zip(
        record.runs[0].candidates.components,
        record.runs[1].candidates.components,
        strict=True,
    ):
        pairs.append(
            dict(
                oe_component_id=oe.candidate_id,
                bid_component_id=bid.candidate_id,
                category=oe.category,
                values=dict(
                    oe_unit_price=str(oe.unit_price.numeric_value),
                    bid_unit_price=str(bid.unit_price.numeric_value),
                ),
            )
        )
    return dict(expected_revision=record.revision, pairs=pairs)


def reviewed(pd, p, record):
    return pd.save_review(
        p, record.session_id, SaveReview.model_validate(review_body(record))
    )


def confirmed(pd, p, record):
    return pd.confirm(
        p,
        record.session_id,
        ConfirmReview(
            expected_revision=record.revision,
            selection=record.selection.__dict__
            if hasattr(record.selection, "__dict__")
            else {
                field: getattr(record.selection, field)
                for field in (
                    "oe_document_id",
                    "bid_document_id",
                    "oe_group_id",
                    "bid_group_id",
                )
            },
            pair_ids=tuple(pair.pair_id for pair in record.pairs),
            verified_issue_ids=tuple(n.issue_id for n in record.notices)
            + tuple(n.issue_id for pair in record.pairs for n in pair.notices),
        ),
    )


def test_real_parser_review_confirmation_boundary_and_exact_classification(workflow):
    pd, p, record, _, _ = workflow
    assert record.revision == 1 and record.selection is None
    with pytest.raises(PDError, match="SOURCE_SELECTION_REQUIRED"):
        pd.evaluate(p, record.session_id, 1)
    record = reviewed(pd, p, selected(pd, p, record))
    pending = pd.evaluate(p, record.session_id, record.revision)
    assert pending.status == "NO_VALID_COMPONENTS"
    assert sum(c.pair_exclusions_count for c in pending.counts) == 2
    assert not pending.result.calculated
    with pytest.raises(FrozenInstanceError):
        pending.exclusions[0].code = "changed"
    record = confirmed(pd, p, record)
    result = pd.evaluate(p, record.session_id, record.revision)
    assert result.status == "COMPLETE"
    assert all(c.classification == "NOT_TIMPANG" for c in result.result.calculated)
    assert pd.get_evaluation(p, record.session_id, result.evaluation_id) is result


def test_text_correction_invalidates_only_related_confirmation_and_snapshot(workflow):
    pd, p, record, _, _ = workflow
    record = confirmed(pd, p, reviewed(pd, p, selected(pd, p, record)))
    previous = pd.evaluate(p, record.session_id, record.revision)
    body = review_body(record)
    for command, pair in zip(body["pairs"], record.pairs, strict=True):
        command["pair_id"] = pair.pair_id
    body["pairs"][0]["values"]["bid_unit_price"] += ".0"
    changed = pd.save_review(p, record.session_id, SaveReview.model_validate(body))
    assert changed.pairs[0].confirmation is None
    assert changed.pairs[1].confirmation == record.pairs[1].confirmation
    assert changed.pairs[0].current.revision == 2
    assert pd.get_evaluation(p, record.session_id, previous.evaluation_id) is previous
    assert previous.pairs[0].confirmation is not None
    with pytest.raises(PDError, match="REVIEW_REVISION_CONFLICT"):
        pd.save_review(p, record.session_id, SaveReview.model_validate(body))


def test_removed_pairs_cannot_reuse_historical_identity(workflow):
    pd, p, record, _, _ = workflow
    record = reviewed(pd, p, selected(pd, p, record))
    old_pair = record.pairs[0]
    empty = pd.save_review(
        p, record.session_id, SaveReview(expected_revision=record.revision, pairs=())
    )
    body = review_body(empty)
    body["pairs"][0]["pair_id"] = old_pair.pair_id
    with pytest.raises(PDError, match="PAIR_IDENTITY_INVALID"):
        pd.save_review(p, record.session_id, SaveReview.model_validate(body))
    body["pairs"][0].pop("pair_id")
    restored = pd.save_review(p, record.session_id, SaveReview.model_validate(body))
    assert restored.pairs[0].pair_id != old_pair.pair_id
    assert restored.pairs[0].confirmation is None


def test_source_replacement_retains_pre_evaluation_provenance(workflow):
    pd, p, record, upload, _ = workflow
    old = record.runs
    replacement = upload(DocumentRole.VENDOR_BID, "111")
    parsed = pd.parser.parse(
        replacement.document_id, pd.documents.read_content(p, replacement.document_id)
    )
    changed = pd.select(
        p,
        record.session_id,
        SelectSources(
            expected_revision=1,
            oe_document_id=old[0].document_id,
            bid_document_id=replacement.document_id,
            oe_group_id=old[0].candidates.groups[0].group_id,
            bid_group_id=parsed.groups[0].group_id,
        ),
    )
    assert changed.runs[1].document_id == replacement.document_id
    assert changed.history[0].runs == old
    assert changed.history[0].runs[1].candidates.components


def test_cleanup_allows_verified_run_review_and_result(workflow):
    pd, p, record, _, documents = workflow
    for run in record.runs:
        documents.cleanup(p, run.document_id)
    record = confirmed(pd, p, reviewed(pd, p, selected(pd, p, record)))
    assert pd.evaluate(p, record.session_id, record.revision).status == "COMPLETE"


@pytest.mark.parametrize("prices", [(None, "2"), ("0", "2"), ("100", "-1")])
def test_acknowledgement_cannot_override_invalid_prices(workflow, prices):
    pd, p, record, _, _ = workflow
    record = selected(pd, p, record)
    body = review_body(record)
    body["pairs"][0]["values"] = dict(
        zip(("oe_unit_price", "bid_unit_price"), prices, strict=True)
    )
    record = pd.save_review(p, record.session_id, SaveReview.model_validate(body))
    with pytest.raises(PDError, match="FINANCIAL_VALIDATION_FAILED"):
        confirmed(pd, p, record)
    assert all(pair.confirmation is None for pair in pd.get(p, record.session_id).pairs)


def test_unpaired_endpoints_are_separate_from_unconfirmed_pair_count(workflow):
    pd, p, record, _, _ = workflow
    record = selected(pd, p, record)
    command = review_body(record)
    command["pairs"] = command["pairs"][:1]
    record = pd.save_review(p, record.session_id, SaveReview.model_validate(command))
    result = pd.evaluate(p, record.session_id, record.revision)
    assert sum(c.pair_exclusions_count for c in result.counts) == 1
    assert sum(c.unpaired_oe_count for c in result.counts) == 1
    assert sum(c.unpaired_bid_count for c in result.counts) == 1
    assert sum(c.component_unresolved_count for c in result.counts) == 3
    assert len(result.unpaired) == 2
    assert {endpoint.endpoint for endpoint in result.unpaired} == {"OE", "BID"}


def test_formula_unit_quantity_notices_require_current_acknowledgement(workflow):
    pd, p, record, upload, _ = workflow
    bid = upload(
        DocumentRole.VENDOR_BID,
        quantity="3",
        unit="kg",
        price_xml=cell("F5", raw="110", formula="100+10") + cell("G5", raw="50"),
    )
    parsed = pd.parser.parse(
        bid.document_id, pd.documents.read_content(p, bid.document_id)
    )
    record = pd.select(
        p,
        record.session_id,
        SelectSources(
            expected_revision=1,
            oe_document_id=record.runs[0].document_id,
            bid_document_id=bid.document_id,
            oe_group_id=record.runs[0].candidates.groups[0].group_id,
            bid_group_id=parsed.groups[0].group_id,
        ),
    )
    record = reviewed(pd, p, record)
    codes = {n.code for pair in record.pairs for n in pair.notices}
    assert {"FORMULA_CACHE_UNVERIFIED", "UNIT_MISMATCH", "QUANTITY_MISMATCH"} <= codes
    assert all(n.sources for pair in record.pairs for n in pair.notices)
    assert all(
        n.pair_revision == pair.current.revision
        for pair in record.pairs
        for n in pair.notices
    )
    with pytest.raises(PDError, match="REVIEW_VERIFICATION_REQUIRED"):
        pd.confirm(
            p,
            record.session_id,
            ConfirmReview(
                expected_revision=record.revision,
                selection={
                    f: getattr(record.selection, f)
                    for f in (
                        "oe_document_id",
                        "bid_document_id",
                        "oe_group_id",
                        "bid_group_id",
                    )
                },
                pair_ids=[pair.pair_id for pair in record.pairs],
                verified_issue_ids=[],
            ),
        )
    record = confirmed(pd, p, record)
    assert pd.evaluate(p, record.session_id, record.revision).result.calculated


def test_review_match_suggestions_are_indexed_once_for_broad_case(workflow):
    from dataclasses import replace

    from test_xlsx_candidates import row

    pd, p, initial, _, docs = workflow
    rows = tuple(
        row(
            n,
            cell(f"A{n}", f"CODE{n}"),
            cell(f"B{n}", f"Pump {n}"),
            cell(f"D{n}", raw="1"),
            cell(f"E{n}", "ea"),
            cell(f"F{n}", raw="100"),
            cell(f"G{n}", raw="50"),
        )
        for n in range(5, 205)
    )
    document_ids = []
    for role in (DocumentRole.OE, DocumentRole.VENDOR_BID):
        document_ids.append(
            docs.upload(
                procurement_id=p,
                vendor_id=initial.vendor_id
                if role == DocumentRole.VENDOR_BID
                else None,
                role=role,
                filename="wide-synthetic.xlsx",
                content_type=MIME,
                content=fixture(*rows),
            ).document_id
        )
    record = pd.create(
        p,
        CreateSession(
            vendor_id=initial.vendor_id,
            oe_document_id=document_ids[0],
            bid_document_id=document_ids[1],
        ),
    )
    record = selected(pd, p, record)
    iterations = []

    class CountedTuple(tuple):
        def __iter__(self):
            iterations.append(True)
            return super().__iter__()

    record = replace(
        record,
        matching=replace(
            record.matching, suggestions=CountedTuple(record.matching.suggestions)
        ),
    )
    pd.repository.publish(record)
    record = reviewed(pd, p, record)
    assert len(record.pairs) == 400
    assert len(iterations) == 1


@pytest.mark.parametrize(
    "change,code",
    [
        ("foreign_component", "PAIR_SOURCE_OR_CATEGORY_INVALID"),
        ("category", "PAIR_SOURCE_OR_CATEGORY_INVALID"),
        ("duplicate", "DUPLICATE_COMPONENT"),
        ("foreign_pair", "PAIR_IDENTITY_INVALID"),
    ],
)
def test_pair_rejections_leave_previous_state_identical(workflow, change, code):
    from uuid import uuid4

    pd, p, record, _, _ = workflow
    record = reviewed(pd, p, selected(pd, p, record))
    command = review_body(record)
    if change == "foreign_component":
        command["pairs"][0]["oe_component_id"] = str(uuid4())
    elif change == "category":
        command["pairs"][0]["category"] = "SERVICE"
    elif change == "duplicate":
        command["pairs"].append(command["pairs"][0])
    else:
        command["pairs"][0]["pair_id"] = str(uuid4())
    with pytest.raises(PDError, match=code):
        pd.save_review(p, record.session_id, SaveReview.model_validate(command))
    assert pd.get(p, record.session_id) is record


def test_exact_noops_reconfirmation_and_stale_selection(workflow):
    pd, p, record, _, _ = workflow
    record = selected(pd, p, record)
    assert selected(pd, p, record) is record
    record = reviewed(pd, p, record)
    command = review_body(record)
    for item_command, pair in zip(command["pairs"], record.pairs, strict=True):
        item_command["pair_id"] = pair.pair_id
    assert (
        pd.save_review(p, record.session_id, SaveReview.model_validate(command))
        is record
    )
    record = confirmed(pd, p, record)
    assert confirmed(pd, p, record) is record
    with pytest.raises(PDError, match="REVIEW_REVISION_CONFLICT"):
        pd.select(
            p,
            record.session_id,
            SelectSources(
                expected_revision=1,
                **{
                    f: getattr(record.selection, f)
                    for f in (
                        "oe_document_id",
                        "bid_document_id",
                        "oe_group_id",
                        "bid_group_id",
                    )
                },
            ),
        )
    assert pd.get(p, record.session_id) is record


def test_quantity_unit_formula_caches_also_require_review(workflow):
    from test_xlsx_candidates import row

    pd, p, initial, _, docs = workflow
    content = fixture(
        row(
            5,
            cell("A5", "A1"),
            cell("B5", "Independent pump"),
            cell("D5", raw="2", formula="1+1"),
            cell("E5", raw="ea", kind="str", formula='"ea"'),
            cell("F5", raw="110"),
            cell("G5", raw="50"),
        )
    )
    bid = docs.upload(
        procurement_id=p,
        vendor_id=initial.vendor_id,
        role=DocumentRole.VENDOR_BID,
        filename="synthetic.xlsx",
        content_type=MIME,
        content=content,
    )
    record = pd.create(
        p,
        CreateSession(
            vendor_id=initial.vendor_id,
            oe_document_id=initial.runs[0].document_id,
            bid_document_id=bid.document_id,
        ),
    )
    record = reviewed(pd, p, selected(pd, p, record))
    assert all(
        "FORMULA_CACHE_UNVERIFIED" in {n.code for n in pair.notices}
        for pair in record.pairs
    )
    for pair in record.pairs:
        notice = next(n for n in pair.notices if n.code == "FORMULA_CACHE_UNVERIFIED")
        assert {"1!D5", "1!E5"} <= {s.locator for s in notice.sources}


def test_source_ack_history_survives_group_reselection(workflow):
    from test_xlsx_candidates import row

    pd, p, initial, _, docs = workflow
    # Independently synthetic unresolved row requires a noncomponent source notice.
    content = fixture(
        item(price_xml=cell("F5", raw="100") + cell("G5", raw="50")),
        row(6, cell("D6", raw="1"), cell("E6", "ea")),
        groups=2,
    )
    source_ids = []
    for role in (DocumentRole.OE, DocumentRole.VENDOR_BID):
        source_ids.append(
            docs.upload(
                procurement_id=p,
                vendor_id=initial.vendor_id
                if role == DocumentRole.VENDOR_BID
                else None,
                role=role,
                filename="synthetic.xlsx",
                content_type=MIME,
                content=content,
            ).document_id
        )
    record = pd.create(
        p,
        CreateSession(
            vendor_id=initial.vendor_id,
            oe_document_id=source_ids[0],
            bid_document_id=source_ids[1],
        ),
    )
    record = selected(pd, p, record)
    assert len(record.notices) == 2
    assert all(len(n.run_ids) == 1 and n.sources for n in record.notices)
    record = confirmed(pd, p, record)
    acknowledged = record.verified_source_issue_ids
    command = SelectSources(
        expected_revision=record.revision,
        oe_document_id=source_ids[0],
        bid_document_id=source_ids[1],
        oe_group_id=record.runs[0].candidates.groups[1].group_id,
        bid_group_id=record.runs[1].candidates.groups[1].group_id,
    )
    changed = pd.select(p, record.session_id, command)
    assert changed.selection_revision == record.selection_revision + 1
    assert changed.verified_source_issue_ids == ()
    assert changed.history[-2].verified_source_issue_ids == acknowledged
    with pytest.raises(PDError, match="REVIEW_ACKNOWLEDGEMENT_INVALID"):
        pd.confirm(
            p,
            record.session_id,
            ConfirmReview(
                expected_revision=changed.revision,
                selection={
                    f: getattr(changed.selection, f)
                    for f in (
                        "oe_document_id",
                        "bid_document_id",
                        "oe_group_id",
                        "bid_group_id",
                    )
                },
                pair_ids=[],
                verified_issue_ids=acknowledged,
            ),
        )
    assert pd.get(p, record.session_id) is changed


def test_evaluation_publication_failure_preserves_prior_results_and_blocks_writes(
    workflow, monkeypatch
):
    pd, p, record, _, _ = workflow
    record = confirmed(pd, p, reviewed(pd, p, selected(pd, p, record)))
    accepted = pd.evaluate(p, record.session_id, record.revision)
    previous = pd.get(p, record.session_id)
    put, restore = pd.repository.put, pd.repository._restore

    def failed_put(value):
        put(value)
        raise RuntimeError("Failure after evaluation append")

    def failed_restore(*args):
        raise RuntimeError("Failure restoring previous snapshot")

    monkeypatch.setattr(pd.repository, "put", failed_put)
    monkeypatch.setattr(pd.repository, "_restore", failed_restore)
    with pytest.raises(PDError, match="SESSION_PUBLICATION_FAILED"):
        pd.evaluate(p, record.session_id, previous.revision)
    assert pd.get(p, record.session_id) is previous
    assert pd.get_evaluation(p, record.session_id, accepted.evaluation_id) is accepted
    with pytest.raises(PDError, match="SESSION_REPAIR_REQUIRED"):
        confirmed(pd, p, previous)
    monkeypatch.setattr(pd.repository, "_restore", restore)
    monkeypatch.setattr(pd.repository, "put", put)
    pd.repository.repair(record.session_id)
    assert pd.get(p, record.session_id) is previous
    assert confirmed(pd, p, previous) is previous


def test_notice_capacity_checked_before_notice_construction(workflow, monkeypatch):
    pd, p, initial, upload, _ = workflow
    bid = upload(DocumentRole.VENDOR_BID, quantity="3", unit="kg")
    record = pd.create(
        p,
        CreateSession(
            vendor_id=initial.vendor_id,
            oe_document_id=initial.runs[0].document_id,
            bid_document_id=bid.document_id,
        ),
    )
    record = selected(pd, p, record)
    pd.notice_limit = 1

    def forbidden(*args, **kwargs):
        pytest.fail("Notice was allocated beyond the remaining capacity")

    monkeypatch.setattr(pd, "_notice", forbidden)
    with pytest.raises(PDError, match="TECHNICAL_CAPACITY_EXCEEDED"):
        reviewed(pd, p, record)
    assert pd.get(p, record.session_id) is record
