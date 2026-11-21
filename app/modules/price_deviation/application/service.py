"""Reviewed pair workflow; source locks precede ownership and session locks."""

from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from app.modules.documents.contracts import DocumentRole

from ..contracts.matching import MatchingError, MatchStatus, comparison
from ..domain.calculation import evaluate_components, validate_component_values
from ..domain.models import Category, MatchedComponent, ReviewStatus, SourceReference
from .models import (
    CategoryCounts,
    EvaluationSnapshot,
    Exclusion,
    Notice,
    PairConfirmation,
    PairRecord,
    PairRevision,
    PDError,
    ReviewVersion,
    Selection,
    SessionRecord,
    SourceRun,
    UnpairedEndpoint,
)


def now():
    return datetime.now(UTC)


def identity():
    return str(uuid4())


class PDService:
    def __init__(
        self, repository, documents, owners, parser, matcher, *, notice_limit=100_000
    ):
        self.repository, self.documents, self.owners = repository, documents, owners
        self.parser, self.matcher = parser, matcher
        self.notice_limit = notice_limit

    def _session(self, p, s):
        record = self.repository.get(s)
        if record is None or record.procurement_id != p:
            raise PDError("RESOURCE_NOT_FOUND", 404)
        return record

    def get(self, p, s):
        self.owners.resolve(p, None)
        with self.repository.transaction():
            return self._session(p, s)

    def _check_revision(self, record, expected):
        self.repository.writable(record.session_id)
        if type(expected) is not int or record.revision != expected:
            raise PDError("REVIEW_REVISION_CONFLICT", 409)

    def _source(self, p, v, d, role):
        metadata = self.documents.get(p, d)
        if (
            metadata.role != role
            or metadata.content_type
            != ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            or metadata.vendor_id != (v if role == DocumentRole.VENDOR_BID else None)
        ):
            raise PDError("SOURCE_ROLE_OR_OWNER_MISMATCH", 409)
        return metadata

    def create(self, p, command):
        self.owners.resolve(p, command.vendor_id)
        spec = (
            (command.oe_document_id, DocumentRole.OE),
            (command.bid_document_id, DocumentRole.VENDOR_BID),
        )
        metadata, runs = [], []
        for doc, role in spec:
            meta = self._source(p, command.vendor_id, doc, role)
            content = self.documents.read_content(p, doc)
            started = now()
            try:
                candidates = self.parser.parse(doc, content)
            except Exception as exc:
                raise PDError("WORKBOOK_PARSE_FAILED", 503) from exc
            if candidates.document_id != doc:
                raise PDError("WORKBOOK_IDENTITY_INVALID", 503)
            runs.append(
                SourceRun(
                    identity(),
                    doc,
                    meta.sha256,
                    self.parser.parser_version,
                    started,
                    now(),
                    candidates,
                )
            )
            metadata.append(meta)
        with ExitStack() as guards:
            for (doc, role), before in zip(spec, metadata, strict=True):
                current, _ = guards.enter_context(self.documents.source_guard(p, doc))
                self._source(p, command.vendor_id, doc, role)
                if current != before:
                    raise PDError("SOURCE_CHANGED", 409)
            self.owners.resolve(p, command.vendor_id)
            with self.repository.transaction():
                record = SessionRecord(identity(), p, command.vendor_id, tuple(runs))
                if self.repository.get(record.session_id) is not None:
                    raise PDError("SESSION_IDENTITY_COLLISION", 503)
                record = replace(
                    record,
                    history=(
                        ReviewVersion(record.runs, 1, 0, None, (), (), (), now()),
                    ),
                )
                self.repository.publish(record)
                return record

    def _updated(self, old, **changes):
        record = replace(old, revision=old.revision + 1, **changes)
        history = ReviewVersion(
            record.runs,
            record.revision,
            record.selection_revision,
            record.selection,
            record.pairs,
            record.notices,
            record.verified_source_issue_ids,
            now(),
        )
        record = replace(record, history=old.history + (history,))
        self.repository.publish(record)
        return record

    def _notice(self, record, code, pair=None, runs=None, sources=()):
        return Notice(
            identity(),
            code,
            pair.pair_id if pair else None,
            record.selection_revision,
            pair.current.revision if pair else None,
            tuple(r.run_id for r in (record.runs if runs is None else runs)),
            tuple(sources),
        )

    def select(self, p, s, command):
        # Snapshot/check first, parse replacement sources without holding PD locks.
        old = self.get(p, s)
        selection = Selection(
            command.oe_document_id,
            command.bid_document_id,
            command.oe_group_id,
            command.bid_group_id,
        )
        with self.repository.transaction():
            self._check_revision(old, command.expected_revision)
        replacements = []
        runs = list(old.runs)
        for index, (doc, role) in enumerate(
            (
                (selection.oe_document_id, DocumentRole.OE),
                (selection.bid_document_id, DocumentRole.VENDOR_BID),
            )
        ):
            if doc == old.runs[index].document_id:
                continue
            meta = self._source(p, old.vendor_id, doc, role)
            content = self.documents.read_content(p, doc)
            started = now()
            try:
                candidate = self.parser.parse(doc, content)
            except Exception as exc:
                raise PDError("WORKBOOK_PARSE_FAILED", 503) from exc
            if candidate.document_id != doc:
                raise PDError("WORKBOOK_IDENTITY_INVALID", 503)
            runs[index] = SourceRun(
                identity(),
                doc,
                meta.sha256,
                self.parser.parser_version,
                started,
                now(),
                candidate,
            )
            replacements.append((doc, role, meta))
        try:
            matching = self.matcher.suggest(
                runs[0].candidates,
                runs[1].candidates,
                oe_group_id=selection.oe_group_id,
                bid_group_id=selection.bid_group_id,
            )
        except MatchingError as exc:
            raise PDError(exc.code, 503 if "CAPACITY" in exc.code else 409) from exc
        with ExitStack() as guards:
            for doc, role, before in replacements:
                current, _ = guards.enter_context(self.documents.source_guard(p, doc))
                self._source(p, old.vendor_id, doc, role)
                if current != before:
                    raise PDError("SOURCE_CHANGED", 409)
            self.owners.resolve(p, old.vendor_id)
            with self.repository.transaction():
                current = self._session(p, s)
                self._check_revision(current, command.expected_revision)
                if selection == current.selection:
                    return current
                draft = replace(
                    current,
                    runs=tuple(runs),
                    selection_revision=current.selection_revision + 1,
                )
                notices = []
                for run in runs:
                    locations = tuple(
                        SourceReference(run.document_id, f"{sh.sheet_id}!layout")
                        for sh in run.candidates.sheets
                        if sh.layout_status != "SUPPORTED"
                    )
                    locations += tuple(
                        SourceReference(run.document_id, f"{n.sheet_id}!row:{n.row}")
                        for n in run.candidates.notices
                        if n.role == "UNCLEAR"
                    )
                    if locations:
                        notices.append(
                            self._notice(
                                draft,
                                "STRUCTURE_REVIEW_REQUIRED",
                                runs=(run,),
                                sources=locations,
                            )
                        )
                return self._updated(
                    current,
                    runs=tuple(runs),
                    selection=selection,
                    matching=matching,
                    selection_revision=draft.selection_revision,
                    pairs=(),
                    notices=tuple(notices),
                    verified_source_issue_ids=(),
                )

    def _components(self, record):
        if record.selection is None:
            raise PDError("SOURCE_SELECTION_REQUIRED", 409)
        return tuple(
            {
                c.candidate_id: c
                for c in run.candidates.components
                if c.group_id == group
            }
            for run, group in zip(
                record.runs,
                (record.selection.oe_group_id, record.selection.bid_group_id),
                strict=True,
            )
        )

    def _pair_notices(self, record, pair, oe, bid, ambiguous, remaining):
        _, codes = comparison(oe, bid)
        codes = set(codes)
        if oe.candidate_id in ambiguous or bid.candidate_id in ambiguous:
            codes.add("AMBIGUOUS_MATCH_REVIEW_REQUIRED")
        evidence = tuple(
            e
            for c in (oe, bid)
            for e in (
                c.code,
                c.description,
                c.unit,
                c.quantity,
                c.unit_price,
                *c.section_context,
            )
            if e is not None
        )
        if any(e.formula is not None for e in evidence):
            codes.add("FORMULA_CACHE_UNVERIFIED")
        if len(codes) > remaining:
            raise PDError("TECHNICAL_CAPACITY_EXCEEDED", 503)
        sources = tuple(
            SourceReference(e.document_id, f"{e.sheet_id}!{e.coordinate}")
            for e in evidence
        )
        return tuple(
            self._notice(record, code, pair, sources=sources) for code in sorted(codes)
        )

    def save_review(self, p, s, command):
        self.owners.resolve(p, None)
        with self.repository.transaction():
            old = self._session(p, s)
            self._check_revision(old, command.expected_revision)
            oe_map, bid_map = self._components(old)
            active = {pair.pair_id: pair for pair in old.pairs}
            ambiguous = set()
            for suggestion in old.matching.suggestions:
                if suggestion.status == MatchStatus.AMBIGUOUS:
                    ambiguous.update(suggestion.oe_candidate_ids)
                    ambiguous.update(suggestion.bid_candidate_ids)
            seen_ids, seen_oe, seen_bid, pairs = set(), set(), set(), []
            remaining = self.notice_limit - len(old.notices)
            if remaining < 0:
                raise PDError("TECHNICAL_CAPACITY_EXCEEDED", 503)
            for item in command.pairs:
                oe, bid = (
                    oe_map.get(item.oe_component_id),
                    bid_map.get(item.bid_component_id),
                )
                if (
                    oe is None
                    or bid is None
                    or oe.category != item.category
                    or bid.category != item.category
                ):
                    raise PDError("PAIR_SOURCE_OR_CATEGORY_INVALID")
                if oe.candidate_id in seen_oe or bid.candidate_id in seen_bid:
                    raise PDError("DUPLICATE_COMPONENT")
                seen_oe.add(oe.candidate_id)
                seen_bid.add(bid.candidate_id)
                previous = active.get(item.pair_id) if item.pair_id else None
                if item.pair_id is not None and (
                    previous is None or item.pair_id in seen_ids
                ):
                    raise PDError("PAIR_IDENTITY_INVALID")
                pair_id = item.pair_id or identity()
                seen_ids.add(pair_id)
                values = tuple(
                    Decimal(v) if v is not None else None
                    for v in (item.values.oe_unit_price, item.values.bid_unit_price)
                )
                revision = PairRevision(
                    previous.current.revision + 1 if previous else 1,
                    oe.candidate_id,
                    bid.candidate_id,
                    item.category,
                    *values,
                    now(),
                    item.values.oe_unit_price,
                    item.values.bid_unit_price,
                )
                if previous and (
                    previous.current.oe_component_id,
                    previous.current.bid_component_id,
                    previous.current.category,
                    previous.current.oe_unit_price,
                    previous.current.bid_unit_price,
                    previous.current.oe_text,
                    previous.current.bid_text,
                ) == (
                    oe.candidate_id,
                    bid.candidate_id,
                    item.category,
                    *values,
                    item.values.oe_unit_price,
                    item.values.bid_unit_price,
                ):
                    if len(previous.notices) > remaining:
                        raise PDError("TECHNICAL_CAPACITY_EXCEEDED", 503)
                    remaining -= len(previous.notices)
                    pairs.append(previous)
                    continue
                pair = PairRecord(
                    pair_id,
                    (previous.history if previous else ()) + (revision,),
                    (),
                    confirmations=previous.confirmations if previous else (),
                )
                pair = replace(
                    pair,
                    notices=self._pair_notices(
                        old, pair, oe, bid, ambiguous, remaining
                    ),
                )
                remaining -= len(pair.notices)
                pairs.append(pair)
            if tuple(pairs) == old.pairs:
                return old
            return self._updated(old, pairs=tuple(pairs))

    def confirm(self, p, s, command):
        self.owners.resolve(p, None)
        with self.repository.transaction():
            old = self._session(p, s)
            self._check_revision(old, command.expected_revision)
            self._components(old)
            if Selection(**command.selection.model_dump()) != old.selection:
                raise PDError("SELECTION_ACKNOWLEDGEMENT_INVALID", 409)
            pair_ids, acknowledged = (
                set(command.pair_ids),
                set(command.verified_issue_ids),
            )
            active = {pair.pair_id: pair for pair in old.pairs}
            if len(pair_ids) != len(command.pair_ids) or pair_ids - active.keys():
                raise PDError("PAIR_IDENTITY_INVALID")
            known = {n.issue_id for n in old.notices}
            for pair in old.pairs:
                known.update(n.issue_id for n in pair.notices)
            if (
                len(acknowledged) != len(command.verified_issue_ids)
                or acknowledged - known
            ):
                raise PDError("REVIEW_ACKNOWLEDGEMENT_INVALID")
            required = {
                n.issue_id
                for pair in old.pairs
                if pair.pair_id in pair_ids
                for n in pair.notices
            }
            if required - acknowledged:
                raise PDError("REVIEW_VERIFICATION_REQUIRED", 409)
            pairs = []
            for pair in old.pairs:
                if pair.pair_id not in pair_ids or pair.confirmation is not None:
                    pairs.append(pair)
                    continue
                issues = validate_component_values(
                    pair.current.oe_unit_price, pair.current.bid_unit_price
                )
                if issues:
                    raise PDError("FINANCIAL_VALIDATION_FAILED", 422, issues)
                confirmation = PairConfirmation(
                    pair.current.revision,
                    old.selection_revision,
                    old.selection,
                    tuple(r.run_id for r in old.runs),
                    tuple(r.sha256 for r in old.runs),
                    tuple(n.issue_id for n in pair.notices),
                    now(),
                )
                pairs.append(
                    replace(
                        pair,
                        confirmation=confirmation,
                        confirmations=pair.confirmations + (confirmation,),
                    )
                )
            source_ids = tuple(
                n.issue_id
                for n in old.notices
                if n.issue_id in acknowledged
                or n.issue_id in old.verified_source_issue_ids
            )
            if (
                tuple(pairs) == old.pairs
                and source_ids == old.verified_source_issue_ids
            ):
                return old
            return self._updated(
                old, pairs=tuple(pairs), verified_source_issue_ids=source_ids
            )

    def evaluate(self, p, s, expected):
        self.owners.resolve(p, None)
        with self.repository.transaction():
            old = self._session(p, s)
            self._check_revision(old, expected)
            oe_map, bid_map = self._components(old)
            confirmed, exclusions = [], []
            for pair in old.pairs:
                value = pair.current
                if pair.confirmation is None:
                    issues = validate_component_values(
                        value.oe_unit_price, value.bid_unit_price
                    )
                    exclusions.append(
                        Exclusion(
                            pair.pair_id,
                            value.category,
                            "FINANCIAL_VALIDATION_FAILED"
                            if issues
                            else "CONFIRMATION_REQUIRED",
                            issues,
                        )
                    )
                    continue
                oe, bid = oe_map[value.oe_component_id], bid_map[value.bid_component_id]
                confirmed.append(
                    MatchedComponent(
                        pair.pair_id,
                        p,
                        old.vendor_id,
                        pair.pair_id,
                        value.category,
                        oe.item_id,
                        bid.item_id,
                        SourceReference(
                            oe.document_id, f"{oe.sheet_id}!{oe.unit_price.coordinate}"
                        ),
                        SourceReference(
                            bid.document_id,
                            f"{bid.sheet_id}!{bid.unit_price.coordinate}",
                        ),
                        value.oe_unit_price,
                        value.bid_unit_price,
                        ReviewStatus.CONFIRMED,
                    )
                )
            evaluation_id = identity()
            result = evaluate_components(
                evaluation_id, p, old.vendor_id, tuple(confirmed)
            )
            exclusions.extend(
                Exclusion(
                    ex.pair_id, ex.category, "FINANCIAL_VALIDATION_FAILED", ex.issues
                )
                for ex in result.excluded
            )
            used_oe = {pair.current.oe_component_id for pair in old.pairs}
            used_bid = {pair.current.bid_component_id for pair in old.pairs}
            unpaired = tuple(
                UnpairedEndpoint(c.candidate_id, c.document_id, c.category, endpoint)
                for mapping, used, endpoint in (
                    (oe_map, used_oe, "OE"),
                    (bid_map, used_bid, "BID"),
                )
                for c in mapping.values()
                if c.candidate_id not in used
            )
            counts = []
            for category in Category:
                paired = sum(ex.category == category for ex in exclusions)
                unpaired_oe = sum(
                    c.category == category and c.candidate_id not in used_oe
                    for c in oe_map.values()
                )
                unpaired_bid = sum(
                    c.category == category and c.candidate_id not in used_bid
                    for c in bid_map.values()
                )
                counts.append(
                    CategoryCounts(
                        category,
                        paired,
                        unpaired_oe,
                        unpaired_bid,
                        paired + unpaired_oe + unpaired_bid,
                    )
                )
            pending = sum(
                n.issue_id not in old.verified_source_issue_ids for n in old.notices
            )
            unresolved = sum(c.component_unresolved_count for c in counts)
            status = (
                "NO_VALID_COMPONENTS"
                if not result.calculated
                else ("PARTIAL" if unresolved or pending else "COMPLETE")
            )
            snapshot = EvaluationSnapshot(
                evaluation_id,
                s,
                old.revision,
                old.selection_revision,
                old.selection,
                old.runs,
                old.pairs,
                old.notices,
                old.verified_source_issue_ids,
                result,
                tuple(exclusions),
                unpaired,
                tuple(counts),
                pending,
                status,
                now(),
            )
            self.repository.publish(
                replace(old, evaluations=old.evaluations + (snapshot,))
            )
            return snapshot

    def get_evaluation(self, p, s, e):
        record = self.get(p, s)
        for result in record.evaluations:
            if result.evaluation_id == e:
                return result
        raise PDError("RESOURCE_NOT_FOUND", 404)
