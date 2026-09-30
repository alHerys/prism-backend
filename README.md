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
