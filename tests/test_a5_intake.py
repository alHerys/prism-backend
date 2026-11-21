import hashlib
import io
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from app.core.config import Settings
from app.main import create_app
from app.modules.a5_intake.contracts import A5Candidate, IntakeError
from app.modules.a5_intake.gemini import GeminiA5Intelligence


def pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def candidate():
    field = {"value": "100", "quote": "Rp 100", "page": 1}
    ratio = {"value": "0.4", "quote": "40%", "page": 1}
    return dict(
        vendor_name="PT Synthetic",
        vendor_quote="PT Synthetic",
        hpb=field,
        hpj=field,
        knb=dict(value=None, quote=None, page=None),
        tkdn_barang=ratio,
        tkdn_jasa=ratio,
    )


class Fake:
    calls = 0

    def extract(self, content):
        self.calls += 1
        return A5Candidate.model_validate(candidate())


def test_candidate_does_not_create_or_confirm_vendor(tmp_path, session_for):
    fake = Fake()
    app = create_app(Settings(upload_root=tmp_path), a5_intelligence=fake)
    with TestClient(app) as client:
        session_for(client)
        result = client.post(
            "/api/form-a5/extractions",
            content=pdf(),
            headers={
                "Content-Type": "application/pdf",
                "X-Document-Filename": "test.pdf",
            },
        )
    assert result.status_code == 200
    assert result.json()["sha256"] == hashlib.sha256(pdf()).hexdigest()
    assert result.json()["candidate"]["knb"]["value"] is None
    assert len(result.json()["warnings"]) == 1
    assert fake.calls == 1


def test_missing_key_fails_closed(tmp_path, session_for):
    app = create_app(
        Settings(upload_root=tmp_path, GEMINI_API_KEY="", DOCUMENT_AI_MODEL="")
    )
    with TestClient(app) as client:
        session_for(client)
        result = client.post(
            "/api/form-a5/extractions",
            content=pdf(),
            headers={
                "Content-Type": "application/pdf",
                "X-Document-Filename": "test.pdf",
            },
        )
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "PROVIDER_NOT_CONFIGURED"


@pytest.mark.parametrize(
    "content,limit,status", [(b"not-pdf", 100, 415), (b"%PDF-" * 100, 10, 413)]
)
def test_invalid_upload_never_calls_provider(
    tmp_path, content, limit, status, session_for
):
    fake = Fake()
    app = create_app(
        Settings(upload_root=tmp_path, max_upload_bytes=limit), a5_intelligence=fake
    )
    with TestClient(app) as client:
        session_for(client)
        result = client.post(
            "/api/form-a5/extractions",
            content=content,
            headers={
                "Content-Type": "application/pdf",
                "X-Document-Filename": "test.pdf",
            },
        )
    assert result.status_code == status
    assert fake.calls == 0


def test_provider_http_boundary_and_schema():
    def respond(request):
        assert request.headers["x-goog-api-key"] == "synthetic-key"
        assert "synthetic-key" not in str(request.url)
        body = json.loads(request.content)
        assert (
            body["contents"][0]["parts"][0]["inlineData"]["mimeType"]
            == "application/pdf"
        )
        assert body["generationConfig"]["responseJsonSchema"]["required"]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {"parts": [{"text": json.dumps(candidate())}]},
                    }
                ]
            },
        )

    adapter = GeminiA5Intelligence(
        "synthetic-key", "test-model", httpx.MockTransport(respond)
    )
    assert adapter.extract(pdf()).vendor_name == "PT Synthetic"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(429, text="private details"),
        httpx.Response(200, json={"candidates": []}),
    ],
)
def test_provider_failure_is_sanitized(response):
    adapter = GeminiA5Intelligence(
        "synthetic-key", "test-model", httpx.MockTransport(lambda _: response)
    )
    with pytest.raises(IntakeError) as error:
        adapter.extract(pdf())
    assert error.value.code in ("PROVIDER_UNAVAILABLE", "INVALID_EXTRACTION")
    assert "private details" not in str(error.value)
