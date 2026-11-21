"""Synthetic faults distinguish publication and response failures safely."""

import asyncio
import logging
import traceback

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.unexpected_errors import SafeResponseAbort, UnexpectedErrorBoundary
from app.main import create_app
from app.modules.documents.contracts import DocumentError

SENTINEL = "PRIVATE_SYNTHETIC_UNEXPECTED_SENTINEL"


@pytest.fixture(autouse=True)
def isolated_operational_logging():
    # In-process PDF worker tests disable logging; production worker is isolated.
    previous = logging.root.manager.disable
    logging.disable(logging.NOTSET)
    try:
        yield
    finally:
        logging.disable(previous)


def test_unexpected_prestart_safe_500_cors_log_and_openapi(
    tmp_path, caplog, session_for
):
    app = create_app(
        Settings(_env_file=None, upload_root=tmp_path, api_docs_enabled=True)
    )

    @app.get("/synthetic-fault")
    def fault():
        raise RuntimeError(SENTINEL)

    @app.get("/synthetic-known-error")
    def known():
        raise DocumentError("DOCUMENT_CONTENT_UNAVAILABLE", 409)

    with TestClient(app) as client:
        session_for(client)
        response = client.get(
            "/synthetic-fault", headers={"Origin": "http://localhost:5173"}
        )
        assert response.status_code == 500
        assert response.json() == {
            "error": {
                "code": "INTERNAL_ERROR",
                "message": "The request could not be completed.",
                "issues": [],
            }
        }
        assert (
            response.headers["access-control-allow-origin"] == "http://localhost:5173"
        )
        assert SENTINEL not in response.text + caplog.text
        assert "UNEXPECTED_HTTP_FAILURE" in caplog.text
        assert all(record.exc_info is None for record in caplog.records)
        assert client.get("/synthetic-known-error").status_code == 409
        schema = client.get("/api/openapi.json").json()
        assert schema["paths"]["/api/hea/procurements"]["post"]["responses"]["500"][
            "content"
        ]["application/json"]["schema"]["$ref"].endswith("/ErrorResponse")


def test_response_failure_does_not_rollback_successful_publication(
    tmp_path, caplog, session_for
):
    app = create_app(Settings(_env_file=None, upload_root=tmp_path))

    @app.get("/synthetic-after-publication")
    def fault():
        app.state.hea_service.create_procurement("Successful synthetic publication")
        raise RuntimeError(SENTINEL)

    with TestClient(app) as client:
        session_for(client)
        assert client.get("/synthetic-after-publication").status_code == 500
        assert len(app.state.hea_service.repository._procurements) == 1
        assert SENTINEL not in caplog.text


def test_poststart_abort_suppresses_original_traceback_and_duplicate_start(caplog):
    sent = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send(
            {"type": "http.response.body", "body": b"partial", "more_body": True}
        )
        raise RuntimeError(SENTINEL)

    async def send(message):
        sent.append(message)

    with pytest.raises(SafeResponseAbort) as error:
        asyncio.run(UnexpectedErrorBoundary(app)({"type": "http"}, None, send))
    rendered = "".join(traceback.format_exception(error.value))
    assert SENTINEL not in rendered + caplog.text
    assert error.value.__suppress_context__
    assert sum(message["type"] == "http.response.start" for message in sent) == 1
    assert sent[-1].get("more_body") is True


@pytest.mark.parametrize("fail_start", [True, False])
def test_send_failure_is_replaced_with_constant_abort(fail_start, caplog):
    attempts = []

    async def app(scope, receive, send):
        if fail_start:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError(SENTINEL)

    async def send(message):
        attempts.append(message)
        raise RuntimeError(SENTINEL)

    with pytest.raises(SafeResponseAbort) as error:
        asyncio.run(UnexpectedErrorBoundary(app)({"type": "http"}, None, send))
    assert len(attempts) == 1
    assert (
        SENTINEL not in "".join(traceback.format_exception(error.value)) + caplog.text
    )


def test_cancellation_is_preserved_without_failure_logging(caplog):
    cancelled = asyncio.CancelledError()

    async def app(scope, receive, send):
        raise cancelled

    with pytest.raises(asyncio.CancelledError) as error:
        asyncio.run(UnexpectedErrorBoundary(app)({"type": "http"}, None, None))
    assert error.value is cancelled
    assert not caplog.records
