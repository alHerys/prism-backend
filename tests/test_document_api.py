"""Raw binary upload contracts and security boundaries, without live providers."""

import hashlib
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_document_validation import make_pdf, make_xlsx

from app.core.config import Settings
from app.main import create_app
from app.modules.documents.contracts import DocumentError


@pytest.fixture
def document_client(tmp_path, session_for):
    application = create_app(
        Settings(upload_root=tmp_path / "runtime", api_docs_enabled=True)
    )
    with TestClient(application) as client:
        session_for(client)
        p = client.post(
            "/api/hea/procurements", json={"name": "Synthetic procurement"}
        ).json()["procurement_id"]
        v = client.post(
            f"/api/hea/procurements/{p}/vendors", json={"name": "Synthetic vendor"}
        ).json()["vendor_id"]
        yield client, application, p, v


def post_pdf(setup, **changes):
    client, _, p, v = setup
    args = dict(
        params={"role": "FORM_A5", "vendor_id": v},
        headers={
            "Content-Type": "application/pdf",
            "X-Document-Filename": "..%2F..%2Fsource.pdf",
        },
        content=make_pdf(),
    )
    args.update(changes)
    return client.post(f"/api/documents/procurements/{p}", **args)


def test_upload_and_metadata_api_with_hea_reference(document_client):
    client, application, p, _ = document_client
    content = make_pdf()
    response = post_pdf(document_client, content=content)
    assert response.status_code == 201
    record = response.json()
    assert record["sha256"] == hashlib.sha256(content).hexdigest()
    assert record["original_filename"] == "../../source.pdf"
    assert record["storage_state"] == "AVAILABLE"
    assert set(record) == {
        "document_id",
        "procurement_id",
        "vendor_id",
        "role",
        "original_filename",
        "content_type",
        "byte_size",
        "sha256",
        "uploaded_at",
        "storage_state",
        "cleaned_at",
    }
    d = record["document_id"]
    assert client.get(f"/api/documents/procurements/{p}/{d}").json() == record
    assert client.get(f"/api/documents/procurements/{p}").json() == [record]
    overview = client.get(f"/api/hea/procurements/{p}").json()
    assert overview["documents"][0]["identity"]["source_document_id"] == d
    assert overview["documents"][0]["candidate_available"] is False
    assert (
        client.get(f"/api/hea/procurements/{p}/documents/{d}/review").status_code == 404
    )
    assert application.state.document_service.read_content(p, d) == content


@pytest.mark.parametrize("role", ("OE", "VENDOR_BID"))
def test_workbook_upload_api(document_client, role):
    client, _, p, v = document_client
    response = client.post(
        f"/api/documents/procurements/{p}",
        params={"role": role, **({"vendor_id": v} if role == "VENDOR_BID" else {})},
        headers={
            "Content-Type": (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
            "X-Document-Filename": "source.xlsx",
        },
        content=make_xlsx(),
    )
    assert response.status_code == 201
    assert response.json()["vendor_id"] == (v if role == "VENDOR_BID" else None)
    assert not client.get(f"/api/hea/procurements/{p}").json()["documents"]


@pytest.mark.parametrize(
    "filename",
    ("%00.pdf", "%0A.pdf", "%FE.pdf", "bad%.pdf", "a" * 2049, "%C3%A9" * 256 + ".pdf"),
)
def test_header_rejection_without_input_leak(document_client, filename):
    response = post_pdf(
        document_client,
        headers={"Content-Type": "application/pdf", "X-Document-Filename": filename},
    )
    assert response.status_code == 422
    assert filename not in response.text
    assert "input" not in response.text


def test_filename_query_is_not_accepted_as_header(document_client):
    _, _, _, v = document_client
    response = post_pdf(
        document_client,
        params={"role": "FORM_A5", "vendor_id": v, "filename": "source.pdf"},
        headers={"Content-Type": "application/pdf"},
    )
    assert response.status_code == 422


@pytest.mark.parametrize("length", (None, "1", "99999999"))
def test_actual_body_limits_even_chunked_or_lying_header(document_client, length):
    client, application, p, v = document_client
    documents = application.state.document_service
    documents.max_upload_bytes = 20
    headers = {"Content-Type": "application/pdf", "X-Document-Filename": "source.pdf"}
    if length is not None:
        headers["Content-Length"] = length
    response = client.post(
        f"/api/documents/procurements/{p}",
        params={"role": "FORM_A5", "vendor_id": v},
        headers=headers,
        content=iter((b"%PDF-", b"x" * 10, b"x" * 10)),
    )
    assert response.status_code == 413
    assert documents.list(p) == ()
    assert list(documents.storage.session.iterdir()) == []


def test_exact_size_boundary(document_client):
    _, application, _, _ = document_client
    content = make_pdf()
    application.state.document_service.max_upload_bytes = len(content)
    assert post_pdf(document_client, content=content).status_code == 201
    assert post_pdf(document_client, content=content + b"x").status_code == 413


@pytest.mark.parametrize(
    "mime,content,status",
    [
        ("text/plain", b"secret source", 415),
        ("application/pdf", b"secret source", 415),
        ("application/pdf", b"%PDF-1.7\nsecret source", 422),
    ],
)
def test_type_and_corruption_safe_errors(document_client, mime, content, status):
    response = post_pdf(
        document_client,
        headers={"Content-Type": mime, "X-Document-Filename": "secret.pdf"},
        content=content,
    )
    assert response.status_code == status
    assert "secret" not in response.text


def test_storage_failure_503_no_public_record(document_client, monkeypatch):
    client, application, p, _ = document_client
    documents = application.state.document_service

    def fail(*args):
        raise OSError("secret path/file/content")

    monkeypatch.setattr(documents.storage, "write", fail)
    response = post_pdf(document_client)
    assert response.status_code == 503
    assert "secret" not in response.text
    assert client.get(f"/api/documents/procurements/{p}").json() == []
    assert client.get(f"/api/hea/procurements/{p}").json()["documents"] == []


def test_foreign_documents_and_unknown_owner_not_accessible(document_client):
    client, _, p, _ = document_client
    d = post_pdf(document_client).json()["document_id"]
    foreign = client.post("/api/hea/procurements", json={"name": "Other"}).json()[
        "procurement_id"
    ]
    assert client.get(f"/api/documents/procurements/{foreign}/{d}").status_code == 404
    assert client.get(f"/api/documents/procurements/{uuid4()}").status_code == 404
    assert client.get(f"/api/documents/procurements/{p}/{uuid4()}").status_code == 404


def test_app_state_and_session_isolation(document_client, tmp_path, session_for):
    client, first, p, _ = document_client
    record = post_pdf(document_client).json()
    second = create_app(Settings(upload_root=tmp_path / "other"))
    with TestClient(second) as another:
        session_for(another)
        assert (
            another.get(
                f"/api/documents/procurements/{p}/{record['document_id']}"
            ).status_code
            == 404
        )
        assert (
            second.state.document_service.storage.session
            != first.state.document_service.storage.session
        )
    assert (
        client.get(
            f"/api/documents/procurements/{p}/{record['document_id']}"
        ).status_code
        == 200
    )


def test_cors_header_and_openapi_binary_schema(document_client):
    client, _, p, _ = document_client
    response = client.options(
        f"/api/documents/procurements/{p}",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "X-Document-Filename, Content-Type",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    schema = client.get("/api/openapi.json").json()
    upload = schema["paths"]["/api/documents/procurements/{p}"]["post"]
    header = next(x for x in upload["parameters"] if x["in"] == "header")
    assert (
        header["name"] == "X-Document-Filename"
        and header["schema"]["maxLength"] == 2048
    )
    assert (
        upload["requestBody"]["content"]["application/pdf"]["schema"]["format"]
        == "binary"
    )
    assert all(
        "candidate" not in path and "extract" not in path
        for path in schema["paths"]
        if path.startswith("/api/documents/")
    )


def test_cleaned_metadata_exposed_with_controlled_internal_read_failure(
    document_client,
):
    client, application, p, _ = document_client
    record = post_pdf(document_client).json()
    d = record["document_id"]
    application.state.document_service.cleanup(p, d)
    response = client.get(f"/api/documents/procurements/{p}/{d}")
    assert response.status_code == 200 and response.json()["storage_state"] == "CLEANED"
    with pytest.raises(DocumentError) as error:
        application.state.document_service.read_content(p, d)
    assert error.value.status == 409


def test_documented_upload_examples_match_public_metadata_contract():
    import json
    from pathlib import Path

    from app.modules.documents.contracts import DocumentRole
    from app.modules.documents.infrastructure.validation import (
        decode_filename,
        file_kind,
    )

    examples = json.loads(
        (
            Path(__file__).parents[1] / "examples/document_upload_requests.json"
        ).read_text()
    )
    for command in examples.values():
        role = DocumentRole(command["query"]["role"])
        filename = decode_filename(command["headers"]["X-Document-Filename"])
        extension, _ = file_kind(filename, command["headers"]["Content-Type"])
        assert extension == ("pdf" if role == DocumentRole.FORM_A5 else "xlsx")
        assert ("vendor_id" in command["query"]) == (role != DocumentRole.OE)
