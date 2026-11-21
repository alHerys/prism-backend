import hashlib
import io

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from app.core.config import Settings
from app.main import create_app
from app.modules.extraction.contracts import (
    ExtractionFailed,
    FormA5Candidate,
    ProviderOutput,
)
from tests.test_local_form_a5_parser import synthetic_pdf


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
    name = "fake"

    def __init__(self, fail=None):
        self.calls = 0
        self.fail = fail

    async def extract(self, content):
        self.calls += 1
        if self.fail:
            raise ExtractionFailed(self.fail)
        return ProviderOutput(candidate=FormA5Candidate.model_validate(candidate()))


def post(client, content):
    return client.post(
        "/api/form-a5/extractions",
        content=content,
        headers={
            "Content-Type": "application/pdf",
            "X-Document-Filename": "test.pdf",
        },
    )


def test_candidate_does_not_create_or_confirm_vendor(tmp_path, session_for):
    fake = Fake()
    app = create_app(Settings(upload_root=tmp_path), form_a5_provider=fake)
    with TestClient(app) as client:
        session_for(client)
        result = post(client, pdf())
        assert client.get("/api/documents").json()["items"] == []
    assert result.status_code == 200
    assert result.json()["sha256"] == hashlib.sha256(pdf()).hexdigest()
    assert result.json()["candidate"]["knb"]["value"] is None
    assert result.json()["candidate"]["komponen_biaya"] is None
    assert result.json()["warnings"] == [
        "Nilai knb perlu dilengkapi dari dokumen sumber."
    ]
    assert fake.calls == 1


def test_a_failed_reading_answers_with_blank_figures(tmp_path, session_for):
    fake = Fake(fail="PROVIDER_DISABLED")
    app = create_app(Settings(upload_root=tmp_path), form_a5_provider=fake)
    with TestClient(app) as client:
        session_for(client)
        result = post(client, pdf())
    assert result.status_code == 200
    body = result.json()
    assert body["candidate"]["vendor_name"] is None
    assert all(
        body["candidate"][f] == {"value": None, "quote": None, "page": None}
        for f in ("hpb", "hpj", "knb", "tkdn_barang", "tkdn_jasa")
    )
    assert body["warnings"] == [
        "Form A5 belum dapat dibaca otomatis. Isi angka dari dokumen."
    ]


def test_the_server_default_reads_locally_without_any_provider_settings(
    tmp_path, session_for
):
    app = create_app(
        Settings(upload_root=tmp_path, GEMINI_API_KEY="", DOCUMENT_AI_MODEL="")
    )
    with TestClient(app) as client:
        session_for(client)
        result = post(client, synthetic_pdf())
    assert result.status_code == 200
    assert result.json()["candidate"]["hpb"]["value"] == "1000"


@pytest.mark.parametrize(
    "content,limit,status", [(b"not-pdf", 100, 415), (b"%PDF-" * 100, 10, 413)]
)
def test_invalid_upload_never_calls_provider(
    tmp_path, content, limit, status, session_for
):
    fake = Fake()
    app = create_app(
        Settings(upload_root=tmp_path, max_upload_bytes=limit), form_a5_provider=fake
    )
    with TestClient(app) as client:
        session_for(client)
        result = post(client, content)
    assert result.status_code == status
    assert fake.calls == 0
