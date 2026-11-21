"""Owned-source publication uses fictional PDFs and injected stateless parser ports."""

import asyncio
import hashlib
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.modules.documents.contracts import DocumentError
from app.modules.hea.application.models import HEAApplicationError
from app.modules.hea.infrastructure.pdf_worker import BudgetExceeded, extract_pdf
from tests.test_local_form_a5_parser import synthetic_pdf


class InlineExtractor:
    async def extract_with_diagnostics(self, *, document_id, pdf_content):
        try:
            return extract_pdf(document_id, pdf_content)
        except BudgetExceeded as error:
            raise DocumentError("EXTRACTION_LIMIT_EXCEEDED") from error


@pytest.fixture
def flow(tmp_path, session_for):
    app = create_app(
        Settings(upload_root=tmp_path / "runtime"), form_a5_extractor=InlineExtractor()
    )
    with TestClient(app) as client:
        session_for(client)
        p = client.post(
            "/api/hea/procurements", json={"name": "Fictional procurement"}
        ).json()["procurement_id"]
        v = client.post(
            f"/api/hea/procurements/{p}/vendors", json={"name": "Fictional vendor"}
        ).json()["vendor_id"]
        content = synthetic_pdf()
        metadata = client.post(
            f"/api/documents/procurements/{p}",
            params={"role": "FORM_A5", "vendor_id": v},
            headers={
                "Content-Type": "application/pdf",
                "X-Document-Filename": "fictional.pdf",
            },
            content=content,
        ).json()
        yield client, app, p, metadata["document_id"], content


def test_uploaded_extract_review_has_immutable_provenance_no_confirmation(flow):
    client, app, p, d, content = flow
    response = client.post(f"/api/hea/procurements/{p}/documents/{d}/extract")
    assert response.status_code == 201
    record = response.json()["record"]
    run = record["extraction_run"]
    assert (
        run["document_id"] == d
        and run["source_sha256"] == hashlib.sha256(content).hexdigest()
    )
    assert run["parser_version"] == "local-form-a5-text-v1/pypdf-6.19.0"
    assert run["candidate_revision"] == 1 and run["started_at"] <= run["completed_at"]
    assert record["review_status"] == "REVIEW_REQUIRED"
    assert record["confirmations"] == []
    assert record["candidate"]["source_document_id"] == d
    assert record["values"]["hpb"] == "1000"
    assert any(n["code"] == "VENDOR_NAME_REVIEW_REQUIRED" for n in record["notices"])
    assert (
        client.post(f"/api/hea/procurements/{p}/documents/{d}/extract").status_code
        == 409
    )
    assert (
        client.get(f"/api/hea/procurements/{p}/documents/{d}/review").json()["record"][
            "extraction_run"
        ]
        == run
    )


@pytest.mark.parametrize(
    "content,headers",
    [
        (b"x", {}),
        (b"{}", {"Content-Length": "0"}),
        (b"x", {"Content-Length": "999999999"}),
    ],
)
def test_nonempty_body_is_rejected_without_parser(flow, content, headers):
    client, app, p, d, _ = flow
    response = client.post(
        f"/api/hea/procurements/{p}/documents/{d}/extract",
        content=content,
        headers=headers,
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "EXTRACTION_BODY_MUST_BE_EMPTY"
    assert app.state.hea_service.repository.get_review(d) is None


def test_foreign_and_unstored_document_cannot_extract(flow):
    client, app, p, d, _ = flow
    for pp, dd in ((str(uuid4()), d), (p, str(uuid4()))):
        assert (
            client.post(
                f"/api/hea/procurements/{pp}/documents/{dd}/extract"
            ).status_code
            == 404
        )


@pytest.mark.parametrize(
    "after_write,compensation_failure", [(False, False), (True, False), (True, True)]
)
def test_publication_failure_is_atomic_or_quarantined_and_source_survives(
    flow, monkeypatch, after_write, compensation_failure
):
    client, app, p, d, content = flow
    repo = app.state.hea_service.repository
    original = repo.put_review

    def fault(record):
        if after_write:
            original(record)
        raise RuntimeError("Private failure")

    monkeypatch.setattr(repo, "put_review", fault)
    if compensation_failure:
        monkeypatch.setattr(
            repo,
            "_rollback_review_publication",
            lambda d: (_ for _ in ()).throw(RuntimeError("Private compensation")),
        )
    response = client.post(f"/api/hea/procurements/{p}/documents/{d}/extract")
    assert response.status_code == 503 and "Private" not in response.text
    assert repo.get_review(d) is None
    assert repo.get_document(d) is not None
    assert app.state.document_service.read_content(p, d) == content
    assert (
        client.get(f"/api/hea/procurements/{p}").json()["documents"][0][
            "candidate_available"
        ]
        is False
    )
    if compensation_failure:
        assert d in repo._quarantined_reviews
    else:
        assert d not in repo._reviews
        monkeypatch.setattr(repo, "put_review", original)
        assert (
            client.post(f"/api/hea/procurements/{p}/documents/{d}/extract").status_code
            == 201
        )


@pytest.mark.parametrize("change", ["cleanup", "tamper"])
def test_final_guard_rechecks_actual_source_after_parser(flow, change):
    client, app, p, d, _ = flow
    documents = app.state.document_service

    class ChangingExtractor(InlineExtractor):
        async def extract_with_diagnostics(self, **kwargs):
            outcome = await super().extract_with_diagnostics(**kwargs)
            if change == "cleanup":
                documents.cleanup(p, d)
            else:
                source = documents.storage.session / d / "source.pdf"
                source.write_bytes(b"replaced")
            return outcome

    app.state.hea_extraction_service.extractor = ChangingExtractor()
    response = client.post(f"/api/hea/procurements/{p}/documents/{d}/extract")
    assert response.status_code == 409
    assert app.state.hea_service.repository.get_review(d) is None


def test_parser_technical_limit_never_publishes_candidate_or_run(flow):
    client, app, p, d, _ = flow

    class LimitedExtractor:
        async def extract_with_diagnostics(self, **kwargs):
            raise DocumentError("EXTRACTION_LIMIT_EXCEEDED")

    app.state.hea_extraction_service.extractor = LimitedExtractor()
    response = client.post(f"/api/hea/procurements/{p}/documents/{d}/extract")
    assert response.status_code == 422
    assert app.state.hea_service.repository.get_review(d) is None


def test_concurrent_parses_final_cas_publishes_one_record(flow):
    _, app, p, d, _ = flow
    service = app.state.hea_extraction_service

    class ConcurrentExtractor(InlineExtractor):
        arrivals = 0

        async def extract_with_diagnostics(self, **kwargs):
            self.arrivals += 1
            while self.arrivals < 2:
                await asyncio.sleep(0)
            return await super().extract_with_diagnostics(**kwargs)

    service.extractor = ConcurrentExtractor()

    async def run():
        return await asyncio.gather(
            service.extract(p, d), service.extract(p, d), return_exceptions=True
        )

    results = asyncio.run(run())
    assert sum(isinstance(r, HEAApplicationError) for r in results) == 1
    assert app.state.hea_service.repository.get_review(d).extraction_run is not None


def test_hea_identity_mismatch_is_rejected_before_parse(flow):
    client, app, p, d, _ = flow
    repo = app.state.hea_service.repository
    original = repo.get_document(d)
    repo.put_document(original.model_copy(update={"vendor_id": str(uuid4())}))
    response = client.post(f"/api/hea/procurements/{p}/documents/{d}/extract")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "DOCUMENT_IDENTITY_MISMATCH"
    assert repo.get_review(d) is None


def test_unknown_diagnostic_cannot_enter_review(flow):
    from app.modules.hea.contracts.diagnostics import ExtractionNote

    client, app, p, d, _ = flow

    class UnknownExtractor(InlineExtractor):
        async def extract_with_diagnostics(self, **kwargs):
            outcome = await super().extract_with_diagnostics(**kwargs)
            return outcome.model_copy(
                update={
                    "notes": (
                        ExtractionNote.model_construct(
                            code="PRIVATE_ARBITRARY", field="document"
                        ),
                    )
                }
            )

    app.state.hea_extraction_service.extractor = UnknownExtractor()
    response = client.post(f"/api/hea/procurements/{p}/documents/{d}/extract")
    assert response.status_code == 503
    assert "PRIVATE_ARBITRARY" not in response.text
    assert app.state.hea_service.repository.get_review(d) is None


def test_unknown_layout_is_visible_missing_review_candidate(flow):
    client, app, p, d, _ = flow
    from app.modules.hea.infrastructure.local_parser import missing_outcome

    class UnsupportedExtractor:
        async def extract_with_diagnostics(self, **kwargs):
            return missing_outcome(d, "UNSUPPORTED_LAYOUT")

    app.state.hea_extraction_service.extractor = UnsupportedExtractor()
    record = client.post(f"/api/hea/procurements/{p}/documents/{d}/extract").json()[
        "record"
    ]
    assert all(value is None for value in record["values"].values())
    assert record["notices"][0]["code"] == "UNSUPPORTED_LAYOUT"
    assert record["extraction_run"]["notes"][0]["code"] == "UNSUPPORTED_LAYOUT"


def test_review_correction_preserves_extraction_run(flow):
    client, app, p, d, _ = flow
    record = client.post(f"/api/hea/procurements/{p}/documents/{d}/extract").json()[
        "record"
    ]
    values = {**record["values"], "hpb": "1001"}
    response = client.put(
        f"/api/hea/procurements/{p}/documents/{d}/review",
        json={"expected_revision": 1, "values": values},
    )
    assert response.status_code == 200
    assert response.json()["record"]["extraction_run"] == record["extraction_run"]
    assert response.json()["record"]["revision"] == 2


@pytest.mark.parametrize("failure", ["exception", "malformed", "foreign"])
def test_adapter_failure_safe_and_no_state_publication(flow, failure):
    client, app, p, d, content = flow

    class FaultedExtractor(InlineExtractor):
        async def extract_with_diagnostics(self, **kwargs):
            if failure == "exception":
                raise RuntimeError("SECRET RAW SOURCE /private/path")
            if failure == "malformed":
                return {"raw": "SECRET RAW SOURCE"}
            return await super().extract_with_diagnostics(
                document_id=str(uuid4()), pdf_content=kwargs["pdf_content"]
            )

    app.state.hea_extraction_service.extractor = FaultedExtractor()
    response = client.post(f"/api/hea/procurements/{p}/documents/{d}/extract")
    assert response.status_code in (422, 503)
    assert "SECRET" not in response.text and "/private" not in response.text
    assert app.state.hea_service.repository.get_review(d) is None
    assert app.state.document_service.read_content(p, d) == content


def test_real_numeric_cap_through_upload_never_publishes(flow):
    from tests.test_local_form_a5_parser import Fragment, table_fragments

    client, app, p, d, _ = flow
    metadata = app.state.document_service.get(p, d)
    fragments = tuple(
        Fragment(f.x, f.y, "9" * 65 if f.y == 610 and f.x == 480 else f.text)
        for f in table_fragments()
    )
    content = synthetic_pdf(fragments, font_size=0.5)
    upload = client.post(
        f"/api/documents/procurements/{p}",
        params={"role": "FORM_A5", "vendor_id": metadata.vendor_id},
        headers={
            "Content-Type": "application/pdf",
            "X-Document-Filename": "bounded.pdf",
        },
        content=content,
    )
    dd = upload.json()["document_id"]
    response = client.post(f"/api/hea/procurements/{p}/documents/{dd}/extract")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "EXTRACTION_LIMIT_EXCEEDED"
    assert app.state.hea_service.repository.get_review(dd) is None


def test_wrong_role_is_422_without_hea_reference(flow):
    from test_document_validation import make_xlsx

    client, app, p, _, _ = flow
    upload = client.post(
        f"/api/documents/procurements/{p}",
        params={"role": "OE"},
        headers={
            "Content-Type": (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
            "X-Document-Filename": "fictional.xlsx",
        },
        content=make_xlsx(),
    )
    d = upload.json()["document_id"]
    response = client.post(f"/api/hea/procurements/{p}/documents/{d}/extract")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "DOCUMENT_ROLE_NOT_EXTRACTABLE"
    assert app.state.hea_service.repository.get_review(d) is None


def test_final_identity_cas_detects_change_during_parser(flow):
    client, app, p, d, _ = flow
    repo = app.state.hea_service.repository

    class IdentityChangingExtractor(InlineExtractor):
        async def extract_with_diagnostics(self, **kwargs):
            outcome = await super().extract_with_diagnostics(**kwargs)
            identity = repo.get_document(d)
            repo.put_document(identity.model_copy(update={"vendor_id": str(uuid4())}))
            return outcome

    app.state.hea_extraction_service.extractor = IdentityChangingExtractor()
    response = client.post(f"/api/hea/procurements/{p}/documents/{d}/extract")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "DOCUMENT_IDENTITY_MISMATCH"
    assert repo.get_review(d) is None


def test_disconnect_cancels_extraction_without_publication(flow):
    from types import SimpleNamespace
    from uuid import UUID

    from app.modules.hea.api.router import extract_document

    _, app, p, d, _ = flow

    async def run():
        started = asyncio.Event()
        cancelled = asyncio.Event()

        class BlockingExtractor:
            async def extract_with_diagnostics(self, **kwargs):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

        app.state.hea_extraction_service.extractor = BlockingExtractor()

        request_app = SimpleNamespace(state=app.state)

        class Request:
            app = request_app

            async def stream(self):
                yield b""

            async def is_disconnected(self):
                return started.is_set()

        with pytest.raises(asyncio.CancelledError):
            await extract_document(UUID(p), UUID(d), Request(), app.state.hea_service)
        assert cancelled.is_set()

    asyncio.run(run())
    assert app.state.hea_service.repository.get_review(d) is None


def test_nonempty_stream_stops_before_unused_chunks(flow):
    from uuid import UUID

    from app.modules.hea.api.router import extract_document

    _, app, p, d, _ = flow

    class Request:
        async def stream(self):
            yield b"x"
            raise AssertionError("Body reader must stop at first nonempty chunk")

    with pytest.raises(DocumentError) as rejected:
        asyncio.run(
            extract_document(UUID(p), UUID(d), Request(), app.state.hea_service)
        )
    assert rejected.value.code == "EXTRACTION_BODY_MUST_BE_EMPTY"
