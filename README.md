# PRISM Backend

Minimal local API baseline using Python 3.14 and FastAPI.

## Setup

Run these commands from the backend repository. Use a Python 3.14 interpreter;
on the initial development machine its path is `/opt/homebrew/bin/python3.14`.

```sh
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
```

The dependency pins were validated on CPython 3.14 on macOS arm64. Other
platforms have not been verified. For runtime dependencies only, install
`requirements.txt` instead.

## Run

```sh
.venv/bin/python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --reload
```

`GET /health` returns `200` with `{"status":"ok"}`. This is an application
liveness check. It does not report readiness of future providers or storage.
OpenAPI documentation is available at `/docs`.

Configuration uses environment variables prefixed with `PRISM_`. An optional
local `.env` file is read from the working directory; environment variables
take precedence. See `.env.example` for non-secret defaults. CORS origins are
an explicit JSON array, defaulting to `["http://localhost:5173"]`; wildcard
origins are rejected. Cross-origin requests permit GET, POST and PUT with
Content-Type, without credentials.

## Verify

```sh
.venv/bin/python -m pytest
.venv/bin/python -m pip check
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .
```

Tests run without external providers, databases, or internal documents.
Local environments, secrets, runtime files, and caches are excluded from Git.

## HEA domain

`app.modules.hea.domain` exposes `calculate_vendor` and `evaluate_vendors`.
Inputs and results are frozen dataclasses; numeric input must be finite `Decimal`
values, with percentages normalized to ratios from 0 to 1. Form data and the
procurement-wide preference pair must explicitly have `CONFIRMED` status.
Constructing an input object does not itself validate or confirm it.

`SAMPLE_POLICY` is provisional and contains versioned thresholds, not preference
values. Calculations use an isolated 50-digit Decimal context and round only the
display amount to whole currency units using `ROUND_HALF_UP`. Rankings use the
unquantized result. Exact ties share a rank (1, 1, 3) without a tiebreaker.

`HEAValidationError.issues` provides field/error-code pairs. Group identity errors
or invalid shared preferences/policy reject the evaluation. Invalid vendors are
excluded with reasons; result status distinguishes `COMPLETE`, `PARTIAL`, and
`NO_VALID_VENDORS`. Negative amounts are provisionally blocked; confirmed zero
amounts are allowed. Decimal capacity failures are explicit validation errors.

The caller supplies the evaluation ID. Returned snapshots retain input, source
reference, preference and policy information. HTTP endpoints, evaluator review,
source parsing, storage, and export are not implemented by this domain package.

## HEA boundary contracts

`app.modules.hea.contracts.extraction` defines immutable Pydantic candidate
schemas. The independently synthetic `examples/form_a5_payload.json` demonstrates
extractor output only; its evidence is fictional and it is not a confirmed input.
All five field slots are required even when a field is missing. Normalized
numbers are finite decimal strings and percentages are ratios. Unreadable values
retain raw text, a null normalized value, and a review status, never an assumed zero.

`FormA5Extractor.extract(document_id=..., pdf_content=...)` is an async protocol
in `contracts.ports`. It returns `FormA5ExtractionPayload`; the application wraps
it in `FormA5ExtractionCandidate` with its own procurement/vendor/document IDs.
Document provenance must match the envelope. No live extractor is implemented.

`contracts.review` defines value-only `FormA5ReviewInput` and
`ProcurementPreferenceInput` request schemas. They reject caller-supplied identity
and confirmation fields. There are no default preference values.

`contracts.mapping` maps internal `FormA5ReviewSnapshot` and
`ProcurementPreferenceSnapshot` records to domain inputs only when their status
is the internal `ReviewStatus.CONFIRMED` enum. Neither a candidate nor a request
schema can be passed to those mappers. Mapping preserves values as `Decimal`;
financial validity is still enforced by domain calculation entrypoints.

Constructing an internal snapshot does not prove evaluator confirmation. The
application workflow below owns that state. Boundary contracts alone do not
implement confirmation, PDF extraction or persistence.

## HEA review workflow and API

Application-owned revisions, explicit document/preference confirmation and
immutable evaluations use **in-memory storage, per application instance**. Use one
backend process. Restart/reload loses all procurement, review and result records.
This is not persistent storage, a production audit trail or authenticated evaluator
identity. Authentication is not implemented for the local demo.

Internal application ingress allocates document references and binds extractor
payloads to them. There is no HTTP upload/candidate ingress, PDF parser or real
provider. An allocated reference with `candidate_available=false` does not claim
that a PDF was uploaded. Fake extraction exists only in tests.

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/hea/procurements` | Create from `name` |
| POST | `/hea/procurements/{p}/vendors` | Create vendor from `name` |
| GET | `/hea/procurements/{p}` | Procurement overview |
| GET / PUT | `/hea/procurements/{p}/documents/{d}/review` | Read / save full review |
| POST | `/hea/procurements/{p}/documents/{d}/confirm` | Confirm document revision |
| PUT | `/hea/procurements/{p}/preferences` | Save both preferences |
| POST | `/hea/procurements/{p}/preferences/confirm` | Confirm preferences |
| POST | `/hea/procurements/{p}/evaluations` | Select documents and calculate |
| GET | `/hea/procurements/{p}/evaluations/{e}` | Read immutable evaluation |

IDs are application-generated UUIDs. Review responses wrap
`{"record": ..., "validation_issues": [...]}`. The record contains original
candidate, nullable draft values, revision/status, notices, corrections,
confirmation history and currently verified notice IDs. The overview includes
vendors/documents, preferences and evaluation summaries. Absent preferences have
revision 0, null values and REVIEW_REQUIRED status.

All five review values must be supplied together. Financial JSON values are finite
decimal strings; ratios are 0–1. No partial form-save or preference defaults are
provided. Requests reject extra fields, including caller identity/status. Missing
values remain null, never zero. Value validation uses domain rules without
calculating or declaring a record confirmed.

Saves and confirmation name `expected_revision`; evaluations also name expected
preference and selected document revisions. Changes advance revision and cancel
active confirmation/notice verification. Identical text is a no-op; `"1"` and
`"1.0"` are different representations. Repeat confirmation is idempotent. Known
ambiguity, vendor-name differences and supplied subtotal findings require explicit
notice verification; verification cannot waive invalid financial values. No PDF
subtotal detector is implemented.

Evaluations explicitly select document IDs, at most one per vendor; a newer
document is never chosen automatically. Confirmed preferences apply to all selected
vendors. Unconfirmed documents are excluded before mapping/calculation. Results
distinguish COMPLETE, PARTIAL and NO_VALID_VENDORS; numeric-capacity failures are
explicit exclusions. Snapshots retain selected revisions, review evidence and
domain input/preference/policy. Edits never mutate previous results. Calculation
leaves confirmed documents CONFIRMED.

Creates/evaluations return 201; reads, saves and confirmation return 200. Errors
use `{"error":{"code":"...","message":"...","issues":[]}}`: 404 for missing
resources in the procurement, 409 for revision/confirmation/duplicate-vendor
conflicts, and 422 for invalid commands/financial values. Errors omit raw rejected
input and Pydantic context. Document/financial payloads are not logged.

### Try and verify

Start with the Run command above and open `/docs`. Creating a procurement/vendor
and saving/confirming preferences is available. Document review still requires
later upload/extraction integration; there is no runtime fake or candidate injection
endpoint. [`examples/hea_review_requests.json`](examples/hea_review_requests.json)
contains fictional commands; replace its document UUID with a registered ID.

The complete review → confirmation → evaluation → correction → new evaluation
flow is reproducible using independent synthetic HTTP integration tests:

```sh
.venv/bin/python -m pytest tests/test_hea_api.py::test_full_http_flow_preserves_decimal_strings_source_and_old_results -v
.venv/bin/python -m pytest tests/test_hea_api.py -v
```

The fixture uses a test-only fake extractor and registers its payload internally.
It does not read a PDF, contact a provider, establish extraction accuracy, or prove
compatibility with Novita. Shared contracts remain at workspace
`docs/data-contracts.md`, outside this Git repository.
