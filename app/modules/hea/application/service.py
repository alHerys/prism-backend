"""Application-owned identities, revisions and review state."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from pydantic import ValidationError

from ..contracts.commands import EvaluateCommand
from ..contracts.extraction import (
    A5_FIELDS,
    ExtractionStatus,
    FormA5ExtractionCandidate,
    FormA5ExtractionPayload,
    FormA5Identity,
    SourceLocation,
)
from ..contracts.mapping import to_procurement_preferences, to_validated_form
from ..contracts.review import (
    FormA5ReviewInput,
    FormA5ReviewSnapshot,
    ProcurementPreferenceInput,
    ProcurementPreferenceSnapshot,
)
from ..domain import (
    EvaluationStatus,
    ExcludedVendor,
    HEAValidationError,
    ProcurementPreferences,
    ReviewStatus,
    ValidatedFormA5,
    ValidationIssue,
    evaluate_vendors,
    validate_form_values,
    validate_preference_values,
)
from .models import (
    Confirmation,
    DocumentSummary,
    DraftFormA5Values,
    EvaluationSnapshot,
    EvaluationSummary,
    ExtractionRun,
    FieldCorrection,
    HEAApplicationError,
    PreferenceRecord,
    PreferenceRevision,
    Procurement,
    ProcurementOverview,
    ReviewNotice,
    ReviewRecord,
    ReviewRevision,
    Vendor,
)
from .ports import HEARepository


def _now() -> datetime:
    return datetime.now(UTC)


def _id() -> str:
    return str(uuid4())


def _name(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HEAApplicationError("NAME_REQUIRED")
    return value


def _revision(expected: int, actual: int) -> None:
    if type(expected) is not int or expected < 0:
        raise HEAApplicationError("INVALID_REVISION")
    if expected != actual:
        raise HEAApplicationError("REVIEW_REVISION_CONFLICT", category="conflict")


def _form_values(
    identity: FormA5Identity, values: DraftFormA5Values
) -> ValidatedFormA5:
    # Value validation only. This is never sent to a calculation or confirmed mapper.
    return ValidatedFormA5(
        procurement_id=identity.procurement_id,
        vendor_id=identity.vendor_id,
        vendor_name=identity.vendor_name,
        source_document_id=identity.source_document_id,
        **{
            f: Decimal(v) if (v := getattr(values, f)) is not None else None
            for f in A5_FIELDS
        },
        review_status=ReviewStatus.REVIEW_REQUIRED,
    )


class HEAService:
    def __init__(self, repository: HEARepository):
        self.repository = repository

    def _procurement(self, procurement_id: str) -> Procurement:
        record = self.repository.get_procurement(procurement_id)
        if record is None:
            raise HEAApplicationError("RESOURCE_NOT_FOUND", category="not_found")
        return record

    def _document(self, procurement_id: str, document_id: str) -> FormA5Identity:
        self._procurement(procurement_id)
        record = self.repository.get_document(document_id)
        if record is None or record.procurement_id != procurement_id:
            raise HEAApplicationError("RESOURCE_NOT_FOUND", category="not_found")
        return record

    def _review(self, procurement_id: str, document_id: str) -> ReviewRecord:
        self._document(procurement_id, document_id)
        record = self.repository.get_review(document_id)
        if record is None:
            raise HEAApplicationError("RESOURCE_NOT_FOUND", category="not_found")
        return record

    def create_procurement(self, name: str) -> Procurement:
        record = Procurement(_id(), _name(name))
        with self.repository.transaction():
            self.repository.put_procurement(record)
        return record

    def create_vendor(self, procurement_id: str, name: str) -> Vendor:
        with self.repository.transaction():
            self._procurement(procurement_id)
            record = Vendor(procurement_id, _id(), _name(name))
            self.repository.put_vendor(record)
            return record

    def allocate_document(self, procurement_id: str, vendor_id: str) -> FormA5Identity:
        """Internal ingress for later upload/extraction; no claim of a stored PDF."""
        with self.repository.transaction():
            self._procurement(procurement_id)
            vendor = self.repository.get_vendor(vendor_id)
            if vendor is None or vendor.procurement_id != procurement_id:
                raise HEAApplicationError("RESOURCE_NOT_FOUND", category="not_found")
            identity = FormA5Identity(
                procurement_id=procurement_id,
                vendor_id=vendor_id,
                vendor_name=vendor.name,
                source_document_id=_id(),
            )
            self.repository.put_document(identity)
            return identity

    def register_candidate(
        self,
        procurement_id: str,
        document_id: str,
        payload: FormA5ExtractionPayload,
        *,
        subtotal_sources: tuple[SourceLocation | None, ...] = (),
        extraction_run: ExtractionRun | None = None,
    ) -> ReviewRecord:
        """Bind provider-independent payload to an allocated application identity.

        subtotal_sources represents findings supplied by a later parser.
        No subtotal discrepancy is detected here.
        """
        if not isinstance(payload, FormA5ExtractionPayload):
            raise HEAApplicationError("CANDIDATE_PAYLOAD_INVALID")
        with self.repository.transaction():
            identity = self._document(procurement_id, document_id)
            if self.repository.get_review(document_id) is not None:
                raise HEAApplicationError(
                    "CANDIDATE_ALREADY_REGISTERED", category="conflict"
                )
            try:
                candidate = FormA5ExtractionCandidate(
                    **identity.model_dump(), payload=payload
                )
            except ValidationError as exc:
                raise HEAApplicationError("CANDIDATE_PROVENANCE_INVALID") from exc
            notices = []
            for field in A5_FIELDS:
                extracted = getattr(payload, field)
                if extracted.extraction_status == ExtractionStatus.AMBIGUOUS:
                    notices.append(
                        ReviewNotice(_id(), "AMBIGUOUS_FIELD", field, extracted.source)
                    )
            detected = payload.detected_vendor_name
            if (
                detected is not None
                and detected.strip().casefold()
                != identity.vendor_name.strip().casefold()
            ):
                notices.append(
                    ReviewNotice(_id(), "VENDOR_NAME_REVIEW_REQUIRED", "vendor_name")
                )
            for source in subtotal_sources:
                if source is not None and (
                    not isinstance(source, SourceLocation)
                    or source.document_id != document_id
                ):
                    raise HEAApplicationError("CANDIDATE_PROVENANCE_INVALID")
                notices.append(
                    ReviewNotice(_id(), "SUBTOTAL_MISMATCH", "subtotal", source)
                )
            if extraction_run is not None:
                if extraction_run.document_id != document_id:
                    raise HEAApplicationError("CANDIDATE_PROVENANCE_INVALID")
                for note in extraction_run.notes:
                    if (
                        note.source is not None
                        and note.source.document_id != document_id
                    ):
                        raise HEAApplicationError("CANDIDATE_PROVENANCE_INVALID")
                    notices.append(
                        ReviewNotice(_id(), note.code, note.field, note.source)
                    )
            values = DraftFormA5Values(
                **{f: getattr(payload, f).normalized_value for f in A5_FIELDS}
            )
            record = ReviewRecord(
                candidate,
                1,
                values,
                ReviewStatus.REVIEW_REQUIRED,
                tuple(notices),
                (ReviewRevision(1, values, _now()),),
                extraction_run=extraction_run,
            )
            self.repository.put_review(record)
            return record

    def get_review(self, procurement_id: str, document_id: str) -> ReviewRecord:
        with self.repository.transaction():
            return self._review(procurement_id, document_id)

    def save_review(
        self,
        procurement_id: str,
        document_id: str,
        expected_revision: int,
        values: FormA5ReviewInput,
    ) -> ReviewRecord:
        if not isinstance(values, FormA5ReviewInput):
            raise HEAApplicationError("REVIEW_INPUT_INVALID")
        with self.repository.transaction():
            record = self._review(procurement_id, document_id)
            _revision(expected_revision, record.revision)
            draft = DraftFormA5Values(**values.model_dump())
            validate_form_values(_form_values(record.candidate, draft))
            if record.values == draft:
                return record
            corrections = tuple(
                FieldCorrection(f, getattr(record.values, f), getattr(draft, f))
                for f in A5_FIELDS
                if getattr(record.values, f) != getattr(draft, f)
            )
            revision = ReviewRevision(record.revision + 1, draft, _now(), corrections)
            updated = replace(
                record,
                revision=revision.revision,
                values=draft,
                review_status=ReviewStatus.REVIEW_REQUIRED,
                verified_issue_ids=(),
                history=record.history + (revision,),
            )
            self.repository.put_review(updated)
            return updated

    def review_value_issues(self, record: ReviewRecord) -> tuple[ValidationIssue, ...]:
        try:
            validate_form_values(_form_values(record.candidate, record.values))
        except HEAValidationError as exc:
            return exc.issues
        return ()

    def confirm_review(
        self,
        procurement_id: str,
        document_id: str,
        expected_revision: int,
        verified_issue_ids: tuple[str, ...],
    ) -> ReviewRecord:
        with self.repository.transaction():
            record = self._review(procurement_id, document_id)
            _revision(expected_revision, record.revision)
            validate_form_values(_form_values(record.candidate, record.values))
            known = {notice.issue_id for notice in record.notices}
            supplied = set(verified_issue_ids)
            if len(supplied) != len(verified_issue_ids) or supplied - known:
                raise HEAApplicationError("REVIEW_ACKNOWLEDGEMENT_INVALID")
            if known - supplied:
                raise HEAApplicationError("REVIEW_VERIFICATION_REQUIRED")
            if record.review_status is ReviewStatus.CONFIRMED:
                return record
            # Store IDs in application notice order, independent of caller ordering.
            verified = tuple(n.issue_id for n in record.notices)
            updated = replace(
                record,
                review_status=ReviewStatus.CONFIRMED,
                verified_issue_ids=verified,
                confirmations=record.confirmations
                + (Confirmation(record.revision, _now(), verified),),
            )
            self.repository.put_review(updated)
            return updated

    def get_preferences(self, procurement_id: str) -> PreferenceRecord:
        with self.repository.transaction():
            self._procurement(procurement_id)
            return self.repository.get_preferences(procurement_id)

    def save_preferences(
        self,
        procurement_id: str,
        expected_revision: int,
        values: ProcurementPreferenceInput,
    ) -> PreferenceRecord:
        if not isinstance(values, ProcurementPreferenceInput):
            raise HEAApplicationError("PREFERENCE_INPUT_INVALID")
        with self.repository.transaction():
            self._procurement(procurement_id)
            record = self.repository.get_preferences(procurement_id)
            _revision(expected_revision, record.revision)
            validate_preference_values(
                ProcurementPreferences(
                    procurement_id,
                    Decimal(values.preferensi_barang),
                    Decimal(values.preferensi_jasa),
                    ReviewStatus.REVIEW_REQUIRED,
                )
            )
            if values == record.values:
                return record
            revision = PreferenceRevision(record.revision + 1, values, _now())
            updated = replace(
                record,
                revision=revision.revision,
                values=values,
                confirmation_status=ReviewStatus.REVIEW_REQUIRED,
                history=record.history + (revision,),
            )
            self.repository.put_preferences(updated)
            return updated

    def confirm_preferences(
        self, procurement_id: str, expected_revision: int
    ) -> PreferenceRecord:
        with self.repository.transaction():
            self._procurement(procurement_id)
            record = self.repository.get_preferences(procurement_id)
            _revision(expected_revision, record.revision)
            if record.values is None:
                raise HEAApplicationError("PREFERENCES_REQUIRED", category="conflict")
            validate_preference_values(
                ProcurementPreferences(
                    procurement_id,
                    Decimal(record.values.preferensi_barang),
                    Decimal(record.values.preferensi_jasa),
                    ReviewStatus.REVIEW_REQUIRED,
                )
            )
            if record.confirmation_status is ReviewStatus.CONFIRMED:
                return record
            updated = replace(
                record,
                confirmation_status=ReviewStatus.CONFIRMED,
                confirmations=record.confirmations
                + (Confirmation(record.revision, _now()),),
            )
            self.repository.put_preferences(updated)
            return updated

    def evaluate(
        self, procurement_id: str, command: EvaluateCommand
    ) -> EvaluationSnapshot:
        if not isinstance(command, EvaluateCommand):
            raise HEAApplicationError("EVALUATION_INPUT_INVALID")
        with self.repository.transaction():
            self._procurement(procurement_id)
            selected = command.documents
            ids = [d.document_id for d in selected]
            if not ids or len(set(ids)) != len(ids):
                raise HEAApplicationError("DOCUMENT_SELECTION_INVALID")
            reviews = tuple(
                self._review(procurement_id, d.document_id) for d in selected
            )
            vendor_ids = [r.candidate.vendor_id for r in reviews]
            if len(set(vendor_ids)) != len(vendor_ids):
                raise HEAApplicationError("DUPLICATE_VENDOR", category="conflict")
            for document, review in zip(selected, reviews, strict=True):
                _revision(document.expected_revision, review.revision)
            preferences = self.repository.get_preferences(procurement_id)
            _revision(command.expected_preferences_revision, preferences.revision)
            if preferences.values is None:
                raise HEAApplicationError("PREFERENCES_REQUIRED", category="conflict")
            if preferences.confirmation_status is not ReviewStatus.CONFIRMED:
                raise HEAApplicationError(
                    "PREFERENCE_CONFIRMATION_REQUIRED", category="conflict"
                )
            mapped_preferences = to_procurement_preferences(
                ProcurementPreferenceSnapshot(
                    procurement_id,
                    preferences.values,
                    preferences.confirmation_status,
                )
            )
            forms = []
            unconfirmed = []
            for review in reviews:
                if review.review_status is not ReviewStatus.CONFIRMED:
                    unconfirmed.append(
                        ExcludedVendor(
                            review.candidate.vendor_id,
                            (
                                ValidationIssue(
                                    "CONFIRMATION_REQUIRED", "review_status"
                                ),
                            ),
                        )
                    )
                    continue
                forms.append(
                    to_validated_form(
                        FormA5ReviewSnapshot(
                            FormA5Identity(
                                **{
                                    f: getattr(review.candidate, f)
                                    for f in FormA5Identity.model_fields
                                }
                            ),
                            FormA5ReviewInput(**review.values.model_dump()),
                            review.review_status,
                        )
                    )
                )
            result = evaluate_vendors(_id(), procurement_id, forms, mapped_preferences)
            excluded_by_vendor = {
                e.vendor_id: e for e in (*result.excluded_vendors, *unconfirmed)
            }
            exclusions = tuple(
                excluded_by_vendor[v] for v in vendor_ids if v in excluded_by_vendor
            )
            status = (
                EvaluationStatus.NO_VALID_VENDORS
                if not result.leaderboard
                else EvaluationStatus.PARTIAL
                if exclusions
                else EvaluationStatus.COMPLETE
            )
            result = replace(result, status=status, excluded_vendors=exclusions)
            snapshot = EvaluationSnapshot(
                _now(), selected, preferences.revision, reviews, result
            )
            self.repository.put_evaluation(snapshot)
            return snapshot

    def get_evaluation(
        self, procurement_id: str, evaluation_id: str
    ) -> EvaluationSnapshot:
        with self.repository.transaction():
            self._procurement(procurement_id)
            record = self.repository.get_evaluation(evaluation_id)
            if record is None or record.result.procurement_id != procurement_id:
                raise HEAApplicationError("RESOURCE_NOT_FOUND", category="not_found")
            return record

    def get_procurement(self, procurement_id: str) -> ProcurementOverview:
        with self.repository.transaction():
            procurement = self._procurement(procurement_id)
            documents = []
            for identity in self.repository.documents(procurement_id):
                review = self.repository.get_review(identity.source_document_id)
                documents.append(
                    DocumentSummary(
                        identity,
                        review is not None,
                        review.revision if review else None,
                        review.review_status if review else None,
                    )
                )
            evaluations = tuple(
                EvaluationSummary(
                    e.result.evaluation_id,
                    e.created_at,
                    e.result.status,
                )
                for e in self.repository.evaluations(procurement_id)
            )
            return ProcurementOverview(
                procurement,
                self.repository.vendors(procurement_id),
                tuple(documents),
                self.repository.get_preferences(procurement_id),
                evaluations,
            )
