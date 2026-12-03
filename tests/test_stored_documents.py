"""Form A5 upload, document list and original download through the HTTP API,
against PostgreSQL. Providers are fakes or the local reader on synthetic PDFs;
nothing leaves the machine."""

import hashlib
import io
import uuid

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from sqlalchemy import select

from app.core.config import Settings
from app.main import create_app
from app.modules.documents.infrastructure.original_files import LocalOriginalFiles
from app.modules.documents.infrastructure.tables import DocumentRow
from app.modules.extraction.contracts import (
    ExtractionFailed,
    FormA5Candidate,
    ProviderOutput,
)
from tests.test_local_form_a5_parser import synthetic_pdf

HTTPS = "https://testserver"
PROCUREMENT = {
    "name": "Pengecatan Tangki Timbun",
    "function_name": "Asset Operation Kalimantan",
    "category": "Jasa",
}


def blank_pdf(pages: int = 1, marker: str = "") -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=100, height=100)
    if marker:
        writer.add_metadata({"/Title": marker})
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def figure(value, quote, page=1):
    return {"value": value, "quote": quote, "page": page}


CANDIDATE = FormA5Candidate.model_validate(
    {
        "vendor_name": "PT Contoh Sintetis",
        "vendor_quote": "Nama Penyedia Jasa: PT Contoh Sintetis",
        "hpb": figure("1000", "1.000"),
        "hpj": figure("2000", "2.000"),
        "knb": figure("50", "50"),
        "tkdn_barang": figure("0.4", "40%"),
        "tkdn_jasa": figure("0.6", "60%"),
    }
)


class FakeProvider:
    name = "fake"

    def __init__(self, *, fail: str | None = None, crash: bool = False):
        self.fail = fail
        self.crash = crash
        self.calls = 0

    async def extract(self, content: bytes) -> ProviderOutput:
        self.calls += 1
        if self.crash:
            raise RuntimeError("private document text")
        if self.fail:
            raise ExtractionFailed(self.fail)
        return ProviderOutput(candidate=CANDIDATE)


@pytest.fixture
def provider():
    return FakeProvider()


@pytest.fixture
def files(tmp_path):
    return LocalOriginalFiles(tmp_path / "originals")


@pytest.fixture
def application(database, tmp_path, provider, files):
    return create_app(
        Settings(_env_file=None, upload_root=tmp_path / "runtime"),  # pyright: ignore[reportCallIssue]
        database=database,
        form_a5_provider=provider,
        original_files=files,
    )


@pytest.fixture
def first(application, session_for):
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client, name="Dewi Evaluator")
        yield client


@pytest.fixture
def second(application, session_for):
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client, name="Raka Evaluator")
        yield client


@pytest.fixture
def owner(first):
    procurement = first.post("/api/procurements", json=PROCUREMENT).json()
    vendor = first.post(
        f"/api/procurements/{procurement['id']}/vendors", json={"name": "PT Satu"}
    ).json()
    return procurement["id"], vendor["id"]


def upload(client, procurement_id, vendor_id, content, *, name="Form A5.pdf", **params):
    query = {"role": "FORM_A5", "vendor_id": vendor_id, **params}
    return client.post(
        f"/api/procurements/{procurement_id}/documents",
        params=query,
        content=content,
        headers={
            "Content-Type": "application/pdf",
            "X-Document-Filename": name.replace(" ", "%20"),
        },
    )


def code(response) -> str:
    return response.json()["error"]["code"]


# --- flow -------------------------------------------------------------------


def test_uploaded_form_a5_is_kept_with_its_candidate_and_seen_by_another_akun(
    first, second, owner, provider
):
    procurement_id, vendor_id = owner
    pdf = blank_pdf()
    response = upload(first, procurement_id, vendor_id, pdf)

    assert response.status_code == 201, response.text
    document = response.json()
    assert document["procurement_id"] == procurement_id
    assert document["vendor_id"] == vendor_id
    assert document["role"] == "FORM_A5"
    assert document["original_filename"] == "Form A5.pdf"
    assert document["sha256"] == hashlib.sha256(pdf).hexdigest()
    assert document["byte_size"] == len(pdf)
    assert document["uploaded_by"]["name"] == "Dewi Evaluator"
    assert document["superseded_by"] is None and document["removed_at"] is None
    extraction = document["extraction"]
    assert extraction["provider"] == "fake"
    assert extraction["status"] == "EXTRACTED"
    assert extraction["candidate"]["hpb"] == figure("1000", "1.000")
    assert extraction["candidate"]["tkdn_barang"]["value"] == "0.4"
    assert extraction["candidate"]["komponen_biaya"] is None
    assert extraction["warnings"] == []
    assert provider.calls == 1

    listed = second.get(f"/api/procurements/{procurement_id}/documents")
    assert listed.status_code == 200
    assert listed.json()["items"] == [document]
    assert second.get("/api/documents").json()["items"] == [document]

    original = second.get(
        f"/api/procurements/{procurement_id}/documents/{document['id']}/content"
    )
    assert original.status_code == 200
    assert original.content == pdf
    assert original.headers["content-type"] == "application/pdf"
    assert original.headers["x-content-type-options"] == "nosniff"
    assert original.headers["cache-control"] == "private, no-store"
    assert original.headers["content-disposition"] == (
        "inline; filename*=UTF-8''Form%20A5.pdf"
    )


def test_upload_records_an_uploaded_activity_with_its_actor(first, second, owner):
    procurement_id, vendor_id = owner
    upload(second, procurement_id, vendor_id, blank_pdf())

    latest = first.get("/api/activities").json()["items"][0]
    assert latest["module"] == "HEA"
    assert latest["type"] == "UPLOADED"
    assert latest["summary"] == "Form A5.pdf selesai dibaca"
    assert latest["actor"]["name"] == "Raka Evaluator"
    assert latest["procurement_id"] == procurement_id


def test_documents_survive_a_restart_of_the_server(
    database, tmp_path, provider, files, session_for, owner, first
):
    procurement_id, vendor_id = owner
    document = upload(first, procurement_id, vendor_id, blank_pdf()).json()

    restarted = create_app(
        Settings(_env_file=None, upload_root=tmp_path / "runtime"),  # pyright: ignore[reportCallIssue]
        database=database,
        form_a5_provider=provider,
        original_files=LocalOriginalFiles(tmp_path / "originals"),
    )
    with TestClient(restarted, base_url=HTTPS) as client:
        session_for(client)
        assert client.get(f"/api/procurements/{procurement_id}/documents").json()[
            "items"
        ] == [document]
        original = client.get(
            f"/api/procurements/{procurement_id}/documents/{document['id']}/content"
        )
    assert original.status_code == 200
    # The app was shut down twice (first client, restarted client); still there.
    assert (
        tmp_path / "originals" / "documents" / document["id"] / "original.pdf"
    ).exists()


def test_the_file_is_stored_under_a_generated_key_never_the_filename(
    first, owner, tmp_path, application
):
    procurement_id, vendor_id = owner
    response = upload(
        first, procurement_id, vendor_id, blank_pdf(), name="..%2F..%2Fx.pdf"
    )
    assert response.status_code == 201
    document = response.json()
    assert document["original_filename"] == "../../x.pdf"
    with application.state.database.transaction() as db:
        row = db.scalar(select(DocumentRow))
        assert row is not None
        assert row.storage_key == f"documents/{document['id']}/original.pdf"
    stored = sorted(p.name for p in (tmp_path / "originals").rglob("*") if p.is_file())
    assert stored == ["original.pdf"]


# --- extraction never fails an upload ---------------------------------------


@pytest.mark.parametrize(
    "provider", [FakeProvider(fail="PROVIDER_DISABLED"), FakeProvider(crash=True)]
)
def test_a_failing_provider_keeps_the_upload_without_a_candidate(
    first, owner, provider, caplog
):
    procurement_id, vendor_id = owner
    response = upload(first, procurement_id, vendor_id, blank_pdf())

    assert response.status_code == 201
    extraction = response.json()["extraction"]
    assert extraction["status"] == "FAILED"
    assert extraction["candidate"] is None
    assert extraction["failure_code"] in ("PROVIDER_DISABLED", "PROVIDER_ERROR")
    assert extraction["warnings"] == [
        "Form A5 belum dapat dibaca otomatis. Isi angka dari dokumen."
    ]
    activity = first.get("/api/activities").json()["items"][0]
    assert activity["summary"] == "Form A5.pdf diunggah"
    assert "private document text" not in caplog.text


def test_the_local_reader_reads_a_synthetic_form_a5(database, tmp_path, session_for):
    application = create_app(
        Settings(_env_file=None, upload_root=tmp_path / "runtime"),  # pyright: ignore[reportCallIssue]
        database=database,
        original_files=LocalOriginalFiles(tmp_path / "originals"),
    )
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client)
        procurement = client.post("/api/procurements", json=PROCUREMENT).json()
        vendor = client.post(
            f"/api/procurements/{procurement['id']}/vendors", json={"name": "PT Satu"}
        ).json()
        response = upload(client, procurement["id"], vendor["id"], synthetic_pdf())

    assert response.status_code == 201, response.text
    extraction = response.json()["extraction"]
    assert extraction["provider"] == "local"
    assert extraction["status"] == "EXTRACTED"
    candidate = extraction["candidate"]
    assert candidate["hpb"]["value"] == "1000"
    assert candidate["hpb"]["page"] == 1
    assert candidate["hpb"]["quote"]
    assert candidate["komponen_biaya"] is None


# --- refusals ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "content_type", "name", "status", "error"),
    [
        (b"not a pdf", "application/pdf", "a.pdf", 415, "DOCUMENT_TYPE_MISMATCH"),
        (b"%PDF-1.7 broken", "application/pdf", "a.pdf", 422, "DOCUMENT_UNREADABLE"),
        (b"", "application/pdf", "a.pdf", 422, "EMPTY_DOCUMENT"),
        (b"PK\x03\x04", "application/pdf", "a.xlsx", 415, "UNSUPPORTED_DOCUMENT"),
        (b"%PDF-", "text/plain", "a.pdf", 415, "UNSUPPORTED_DOCUMENT"),
    ],
)
def test_files_that_are_not_readable_pdfs_are_refused_before_extraction(
    first, owner, provider, content, content_type, name, status, error
):
    procurement_id, vendor_id = owner
    response = first.post(
        f"/api/procurements/{procurement_id}/documents",
        params={"role": "FORM_A5", "vendor_id": vendor_id},
        content=content,
        headers={"Content-Type": content_type, "X-Document-Filename": name},
    )
    assert response.status_code == status
    assert code(response) == error
    assert provider.calls == 0
    assert (
        first.get(f"/api/procurements/{procurement_id}/documents").json()["items"] == []
    )


def test_a_locked_pdf_is_refused(first, owner, provider):
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.encrypt("synthetic")
    buffer = io.BytesIO()
    writer.write(buffer)
    procurement_id, vendor_id = owner
    response = upload(first, procurement_id, vendor_id, buffer.getvalue())
    assert response.status_code == 422
    assert code(response) == "ENCRYPTED_DOCUMENT"
    assert provider.calls == 0


def test_a_file_over_the_limit_is_refused(database, tmp_path, session_for, provider):
    application = create_app(
        Settings(_env_file=None, upload_root=tmp_path, max_upload_bytes=200),  # pyright: ignore[reportCallIssue]
        database=database,
        form_a5_provider=provider,
        original_files=LocalOriginalFiles(tmp_path / "originals"),
    )
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client)
        procurement = client.post("/api/procurements", json=PROCUREMENT).json()
        vendor = client.post(
            f"/api/procurements/{procurement['id']}/vendors", json={"name": "PT Satu"}
        ).json()
        response = upload(client, procurement["id"], vendor["id"], blank_pdf(pages=5))
    assert response.status_code == 413
    assert code(response) == "DOCUMENT_TOO_LARGE"
    assert provider.calls == 0


def test_a_pdf_may_be_10_mib_and_a_spreadsheet_50_mib_by_default():
    settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
    assert settings.max_upload_bytes == 10 * 1024 * 1024
    assert settings.max_spreadsheet_bytes == 50 * 1024 * 1024


def test_owner_is_checked_against_procurement_and_vendor_tables(first, owner):
    procurement_id, vendor_id = owner
    other = first.post("/api/procurements", json=PROCUREMENT).json()
    unknown = str(uuid.uuid4())

    assert (
        code(upload(first, unknown, vendor_id, blank_pdf())) == "PROCUREMENT_NOT_FOUND"
    )
    assert (
        code(upload(first, procurement_id, unknown, blank_pdf())) == "VENDOR_NOT_FOUND"
    )
    # A Vendor of another Pengadaan is not this Pengadaan's Vendor.
    wrong = upload(first, other["id"], vendor_id, blank_pdf())
    assert wrong.status_code == 404
    assert code(wrong) == "VENDOR_NOT_FOUND"
    assert first.get(f"/api/procurements/{unknown}/documents").status_code == 404


@pytest.mark.parametrize(
    "params", [{"role": "OE"}, {"role": "FORM_A5", "vendor_id": None}]
)
def test_only_a_vendor_form_a5_can_be_uploaded_here(first, owner, params):
    procurement_id, vendor_id = owner
    query = {"vendor_id": vendor_id, **params}
    query = {k: v for k, v in query.items() if v is not None}
    response = first.post(
        f"/api/procurements/{procurement_id}/documents",
        params=query,
        content=blank_pdf(),
        headers={"Content-Type": "application/pdf", "X-Document-Filename": "a.pdf"},
    )
    assert response.status_code == 422
    assert code(response) == "INVALID_DOCUMENT_ROLE"


def test_a_vendor_keeps_one_current_form_a5_and_a_replacement_names_it(first, owner):
    procurement_id, vendor_id = owner
    old = upload(first, procurement_id, vendor_id, blank_pdf(marker="old")).json()

    second_upload = upload(first, procurement_id, vendor_id, blank_pdf(marker="new"))
    assert second_upload.status_code == 409
    assert code(second_upload) == "FORM_A5_EXISTS"

    stale = upload(
        first,
        procurement_id,
        vendor_id,
        blank_pdf(marker="new"),
        replaces=str(uuid.uuid4()),
    )
    assert stale.status_code == 409
    assert code(stale) == "STALE_REVISION"

    new = upload(
        first,
        procurement_id,
        vendor_id,
        blank_pdf(marker="new"),
        name="Form A5 revisi.pdf",
        replaces=old["id"],
    )
    assert new.status_code == 201
    items = first.get(f"/api/procurements/{procurement_id}/documents").json()["items"]
    assert [(d["id"], d["superseded_by"]) for d in items] == [
        (old["id"], new.json()["id"]),
        (new.json()["id"], None),
    ]
    # The replaced original stays readable.
    assert (
        first.get(
            f"/api/procurements/{procurement_id}/documents/{old['id']}/content"
        ).status_code
        == 200
    )
    summary = first.get("/api/activities").json()["items"][0]["summary"]
    assert summary == "Form A5 revisi.pdf menggantikan Form A5.pdf"


def test_the_same_pdf_cannot_be_current_twice_in_one_procurement(first, owner):
    procurement_id, vendor_id = owner
    other_vendor = first.post(
        f"/api/procurements/{procurement_id}/vendors", json={"name": "PT Dua"}
    ).json()
    pdf = blank_pdf()
    assert upload(first, procurement_id, vendor_id, pdf).status_code == 201
    duplicate = upload(first, procurement_id, other_vendor["id"], pdf)
    assert duplicate.status_code == 409
    assert code(duplicate) == "DUPLICATE_DOCUMENT"


def test_every_document_route_needs_a_session(application, owner):
    procurement_id, vendor_id = owner
    with TestClient(application, base_url=HTTPS) as anonymous:
        routes = [
            anonymous.get("/api/documents"),
            anonymous.get(f"/api/procurements/{procurement_id}/documents"),
            anonymous.get(
                f"/api/procurements/{procurement_id}/documents/{uuid.uuid4()}/content"
            ),
            upload(anonymous, procurement_id, vendor_id, blank_pdf()),
            anonymous.post(
                "/api/form-a5/extractions",
                content=blank_pdf(),
                headers={
                    "Content-Type": "application/pdf",
                    "X-Document-Filename": "a.pdf",
                },
            ),
        ]
    assert [r.status_code for r in routes] == [401] * 5


def test_a_changed_original_is_not_served(first, owner, tmp_path):
    procurement_id, vendor_id = owner
    document = upload(first, procurement_id, vendor_id, blank_pdf()).json()
    path = tmp_path / "originals" / "documents" / document["id"] / "original.pdf"
    path.chmod(0o600)
    path.write_bytes(blank_pdf(marker="tampered"))

    response = first.get(
        f"/api/procurements/{procurement_id}/documents/{document['id']}/content"
    )
    assert response.status_code == 409
    assert code(response) == "DOCUMENT_CONTENT_INTEGRITY_FAILED"


def test_an_unknown_document_is_not_found(first, owner):
    procurement_id, _ = owner
    response = first.get(
        f"/api/procurements/{procurement_id}/documents/{uuid.uuid4()}/content"
    )
    assert response.status_code == 404
