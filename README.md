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
origins are rejected. The baseline permits cross-origin GET requests without
credentials. Additional methods will be configured when feature APIs need them.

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
