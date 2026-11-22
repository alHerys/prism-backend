"""Discarding an upload that was never confirmed (Hery, 22 November 2026): its
rows and its original file are deleted. A document confirmed once keeps the
removal rules. Every file and value here is invented."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.config import Settings
from app.main import create_app
from app.modules.documents.infrastructure.original_files import LocalOriginalFiles
from app.modules.documents.infrastructure.tables import (
    DocumentRow,
    ExtractionCandidateRow,
    FormA5ReviewRow,
    SpreadsheetReviewRow,
)
from tests.test_form_a5_review import FIVE
from tests.test_spreadsheet_documents import FIX, xlsx
from tests.test_spreadsheet_documents import confirm as confirm_sheet
from tests.test_spreadsheet_documents import upload as upload_sheet
from tests.test_stored_documents import (
    HTTPS,
    PROCUREMENT,
    FakeProvider,
    blank_pdf,
    code,
    upload,
)


@pytest.fixture
def files(tmp_path):
    return LocalOriginalFiles(tmp_path / "originals")


@pytest.fixture
def application(database, tmp_path, files):
    return create_app(
        Settings(_env_file=None, upload_root=tmp_path / "runtime"),  # pyright: ignore[reportCallIssue]
        database=database,
        form_a5_provider=FakeProvider(),
        original_files=files,
    )


@pytest.fixture
def first(application, session_for):
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client, name="Dewi Evaluator")
        yield client


@pytest.fixture
def owner(first):
    procurement = first.post("/api/procurements", json=PROCUREMENT).json()
    vendor = first.post(
        f"/api/procurements/{procurement['id']}/vendors", json={"name": "PT Satu"}
    ).json()
    return procurement["id"], vendor["id"]


def path(document, suffix=""):
    return (
        f"/api/procurements/{document['procurement_id']}"
        f"/documents/{document['id']}{suffix}"
    )


def discard(client, document, revision=1):
    return client.post(
        path(document, "/discard"), params={"expected_revision": revision}
    )


def stored_key(database, document_id):
    with database.transaction() as session:
        return session.get_one(DocumentRow, document_id).storage_key


def rows_of(database, document_id) -> dict[str, int]:
    with database.transaction() as session:
        return {
            table.__name__: session.scalar(
                select(func.count()).where(table.document_id == document_id)
            )
            or 0
            for table in (ExtractionCandidateRow, FormA5ReviewRow, SpreadsheetReviewRow)
        } | {
            "DocumentRow": session.scalar(
                select(func.count()).where(DocumentRow.id == document_id)
            )
            or 0
        }


def activities(client):
    return client.get("/api/activities").json()["items"]


def test_a_discarded_form_a5_leaves_no_rows_and_no_file(first, owner, database, files):
    document = upload(first, owner[0], owner[1], blank_pdf()).json()
    key = stored_key(database, document["id"])
    assert (files.root / key).exists()

    response = discard(first, document)

    assert response.status_code == 204, response.text
    assert set(rows_of(database, document["id"]).values()) == {0}
    assert not (files.root / key).exists()
    assert not (files.root / key).parent.exists()
    assert first.get(f"/api/procurements/{owner[0]}/documents").json()["items"] == []
    entry = activities(first)[0]
    assert (entry["type"], entry["summary"]) == ("REMOVED", "Form A5.pdf dibuang")
    # The vendor can upload a Form A5 again.
    assert upload(first, owner[0], owner[1], blank_pdf()).status_code == 201


def test_a_corrected_form_a5_not_yet_confirmed_can_be_discarded(first, owner, database):
    document = upload(first, owner[0], owner[1], blank_pdf()).json()
    saved = first.put(
        path(document, "/review"), json={"expected_revision": 1, "values": FIVE}
    )
    revision = saved.json()["review"]["revision"]

    assert discard(first, document, revision + 1).status_code == 409
    assert discard(first, document, revision).status_code == 204
    assert set(rows_of(database, document["id"]).values()) == {0}


def test_a_form_a5_confirmed_once_is_never_discarded(first, owner, database, files):
    document = upload(first, owner[0], owner[1], blank_pdf()).json()
    saved = first.put(
        path(document, "/review"), json={"expected_revision": 1, "values": FIVE}
    ).json()["review"]
    confirmed = first.post(
        path(document, "/review/confirmation"),
        json={
            "expected_revision": saved["revision"],
            "verified_issue_ids": [w["id"] for w in saved["warnings"]],
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    refused = discard(first, document, saved["revision"])
    assert refused.status_code == 409
    assert code(refused) == "DOCUMENT_CONFIRMED"

    # Sent back to review by a correction, it still was confirmed once.
    corrected = first.put(
        path(document, "/review"),
        json={
            "expected_revision": saved["revision"],
            "values": {**FIVE, "hpb": "1500"},
        },
    ).json()["review"]
    assert corrected["status"] == "REVIEW_REQUIRED"
    refused = discard(first, document, corrected["revision"])
    assert code(refused) == "DOCUMENT_CONFIRMED"
    assert (files.root / stored_key(database, document["id"])).exists()


def test_discarding_a_replacement_gives_the_form_a5_it_replaced_back(first, owner):
    old = upload(first, owner[0], owner[1], blank_pdf(marker="old")).json()
    new = upload(
        first,
        owner[0],
        owner[1],
        blank_pdf(marker="new"),
        name="Baru.pdf",
        replaces=old["id"],
    ).json()

    assert discard(first, new).status_code == 204

    items = first.get(f"/api/procurements/{owner[0]}/documents").json()["items"]
    assert [(d["id"], d["superseded_by"]) for d in items] == [(old["id"], None)]


def test_a_removed_document_is_not_discarded(first, owner):
    document = upload(first, owner[0], owner[1], blank_pdf()).json()
    first.delete(path(document), params={"expected_revision": 1})
    assert code(discard(first, document)) == "DOCUMENT_REMOVED"


def test_an_unknown_document_is_not_found(first, owner):
    document = {
        "procurement_id": owner[0],
        "id": "00000000-0000-4000-8000-000000000000",
    }
    assert discard(first, document).status_code == 404


def test_an_unconfirmed_oe_is_discarded_and_a_confirmed_one_is_not(
    first, owner, database, files
):
    oe = upload_sheet(first, owner[0]).json()
    root = files.root
    key = stored_key(database, oe["id"])
    assert (root / key).exists()

    assert discard(first, oe).status_code == 204
    assert set(rows_of(database, oe["id"]).values()) == {0}
    assert not (root / key).exists()
    assert activities(first)[0]["summary"] == "OE.xlsx dibuang"

    again = upload_sheet(first, owner[0]).json()
    assert confirm_sheet(first, again, 1, [FIX]).status_code == 200
    assert code(discard(first, again, 2)) == "DOCUMENT_CONFIRMED"


def test_an_unconfirmed_rincian_penawaran_is_discarded(first, owner, database):
    offer = upload_sheet(
        first,
        owner[0],
        role="VENDOR_BID",
        vendor_id=owner[1],
        content=xlsx("penawaran"),
    )
    assert offer.status_code == 201, offer.text
    assert discard(first, offer.json()).status_code == 204
    assert set(rows_of(database, offer.json()["id"]).values()) == {0}


def test_discarding_needs_a_session(application, first, owner):
    document = upload(first, owner[0], owner[1], blank_pdf()).json()
    with TestClient(application, base_url=HTTPS) as anonymous:
        assert discard(anonymous, document).status_code == 401
