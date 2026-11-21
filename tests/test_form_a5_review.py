"""Review, confirmation and removal of a stored Form A5 through the HTTP API,
against PostgreSQL. The rules are the frontend's (review.ts, cost-components.ts)
and DEC-023; every figure here is invented."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.core.config import Settings
from app.main import create_app
from app.modules.documents.infrastructure.tables import FormA5ReviewRow
from app.modules.extraction.contracts import (
    ExtractionFailed,
    FormA5Candidate,
    ProviderOutput,
)
from tests.test_stored_documents import (
    CANDIDATE,
    HTTPS,
    PROCUREMENT,
    blank_pdf,
    code,
    figure,
    upload,
)


def amounts(domestic, foreign, total, page=2):
    return {
        "domestic": figure(domestic, domestic, page),
        "foreign": figure(foreign, foreign, page),
        "total": figure(total, total, page),
    }


# Invented table. Computed: Barang 500000 + 300000 = 800000, Jasa 200000,
# jumlah 1000000, Jumlah Nilai Penawaran 1000000 + KNB 50 = 1000050.
# Jasa line prints 200003: Rp3 off, used silently (DEC-023).
TABLE = {
    "goods": [
        {"name": "Biaya Material Langsung", **amounts("400000", "300000", "700000")},
        {"name": "Biaya Peralatan", **amounts("100000", "0", "100000")},
    ],
    "services": [
        {"name": "Biaya Tenaga Kerja", **amounts("200000", "0", "200003")},
    ],
    "printed": {
        "goods": amounts("500000", "300000", "800000"),
        "services": amounts("200000", "0", "200000"),
        "combined": amounts("700000", "300000", "1000000"),
        "offer_total": figure("1000050", "1.000.050", 2),
    },
}
WITH_TABLE = FormA5Candidate.model_validate(
    {
        **CANDIDATE.model_dump(mode="json"),
        # Printed HPB is Rp1 off the table; HPB becomes the computed sub jumlah.
        "hpb": figure("800001", "800.001"),
        "hpj": figure("200000", "200.000"),
        "komponen_biaya": TABLE,
    }
)


class Provider:
    name = "fake"

    def __init__(self):
        self.candidate = CANDIDATE
        self.warnings: tuple[str, ...] = ()
        self.fail = False

    async def extract(self, content: bytes) -> ProviderOutput:
        if self.fail:
            raise ExtractionFailed("UNSUPPORTED_LAYOUT")
        return ProviderOutput(candidate=self.candidate, warnings=self.warnings)


@pytest.fixture
def provider():
    return Provider()


@pytest.fixture
def application(database, tmp_path, provider):
    return create_app(
        Settings(_env_file=None, upload_root=tmp_path / "runtime"),  # pyright: ignore[reportCallIssue]
        database=database,
        form_a5_provider=provider,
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


@pytest.fixture
def document(first, owner):
    procurement_id, vendor_id = owner
    response = upload(first, procurement_id, vendor_id, blank_pdf())
    assert response.status_code == 201, response.text
    return response.json()


def path(document, suffix=""):
    return (
        f"/api/procurements/{document['procurement_id']}"
        f"/documents/{document['id']}{suffix}"
    )


FIVE = {
    "hpb": "1000",
    "hpj": "2000",
    "knb": "50",
    "tkdn_barang": "0.4",
    "tkdn_jasa": "0.6",
}


def save(client, document, revision, table=None, **values):
    body = {"expected_revision": revision, "values": {**FIVE, **values}}
    if table is not None:
        body["komponen_biaya"] = table
    return client.put(path(document, "/review"), json=body)


def confirm(client, document, revision, verified=()):
    return client.post(
        path(document, "/review/confirmation"),
        json={"expected_revision": revision, "verified_issue_ids": list(verified)},
    )


def activities(client):
    return client.get("/api/activities").json()["items"]


# --- reading -----------------------------------------------------------------


def test_an_uploaded_form_a5_starts_its_review_from_the_candidate(document, second):
    review = document["review"]
    assert review["revision"] == 1
    assert review["status"] == "REVIEW_REQUIRED"
    assert review["values"] == FIVE
    assert review["komponen_biaya"] is None
    assert review["warnings"] == []
    assert review["corrected_fields"] == []
    assert review["confirmed_by"] is None

    assert second.get(path(document, "/review")).json() == review
    assert second.get(path(document)).json() == document


# --- correcting and confirming -----------------------------------------------


def test_a_correction_is_kept_beside_the_candidate_and_seen_by_another_akun(
    first, second, document
):
    response = save(first, document, 1, hpb="1500.50", tkdn_jasa="0.75")
    assert response.status_code == 200, response.text
    review = response.json()["review"]
    assert review["revision"] == 2
    assert review["values"]["hpb"] == "1500.5"
    assert review["values"]["tkdn_jasa"] == "0.75"
    assert review["corrected_fields"] == ["hpb", "tkdn_jasa"]
    assert review["updated_by"]["name"] == "Dewi Evaluator"

    seen = second.get(path(document)).json()
    assert seen["review"] == review
    # The candidate stays as read.
    assert seen["extraction"]["candidate"]["hpb"]["value"] == "1000"

    latest = activities(second)[0]
    assert (latest["type"], latest["module"]) == ("CORRECTED", "HEA")
    assert latest["summary"] == "Nilai Form A5.pdf diperbarui"
    assert latest["actor"]["name"] == "Dewi Evaluator"


def test_confirming_records_who_confirmed_and_another_akun_sees_it(
    first, second, document
):
    response = confirm(second, document, 1)
    assert response.status_code == 200, response.text
    review = response.json()["review"]
    assert review["status"] == "CONFIRMED"
    assert review["revision"] == 1
    assert review["confirmed_by"]["name"] == "Raka Evaluator"
    assert first.get(path(document)).json()["review"] == review

    latest = activities(first)[0]
    assert latest["type"] == "CONFIRMED"
    assert latest["summary"] == "Form A5.pdf dikonfirmasi"
    assert latest["actor"]["name"] == "Raka Evaluator"

    # Confirming again changes nothing and records nothing.
    assert confirm(first, document, 1).json()["review"] == review
    assert activities(first)[0]["id"] == latest["id"]


def test_saving_the_same_figures_changes_nothing(first, document):
    response = save(first, document, 1, hpb="1000.00")
    assert response.json()["review"] == document["review"]
    assert activities(first)[0]["type"] == "UPLOADED"


def test_a_correction_after_confirmation_undoes_it(first, second, document):
    confirm(first, document, 1)
    review = save(second, document, 1, knb="75").json()["review"]
    assert review["status"] == "REVIEW_REQUIRED"
    assert review["revision"] == 2
    assert review["confirmed_at"] is None and review["confirmed_by"] is None
    assert confirm(first, document, 2).json()["review"]["status"] == "CONFIRMED"


def test_a_change_based_on_an_old_revision_is_refused(first, second, document):
    assert save(first, document, 1, hpb="1100").status_code == 200

    stale = save(second, document, 1, hpb="1200")
    assert stale.status_code == 409
    assert code(stale) == "STALE_REVISION"
    assert confirm(second, document, 1).status_code == 409
    removal = second.delete(path(document), params={"expected_revision": 1})
    assert code(removal) == "STALE_REVISION"
    assert second.get(path(document)).json()["review"]["values"]["hpb"] == "1100"


@pytest.mark.parametrize(
    "values",
    [
        {"tkdn_barang": "1.5"},
        {"tkdn_jasa": "85"},
        {"hpb": "-1"},
        {"hpb": "1.000.000"},
        {"knb": ""},
        {"hpj": "1e5"},
    ],
)
def test_figures_must_be_nonnegative_decimals_and_tkdn_a_ratio(first, document, values):
    response = save(first, document, 1, **values)
    assert response.status_code == 422
    assert code(response) == "INVALID_VALUE"


def test_a_save_names_only_known_fields_and_never_an_actor(first, document):
    body = {"expected_revision": 1, "values": FIVE, "status": "CONFIRMED"}
    assert first.put(path(document, "/review"), json=body).status_code == 422
    body = {"expected_revision": 1, "values": {**FIVE, "actor": "x"}}
    assert first.put(path(document, "/review"), json=body).status_code == 422


# --- warnings ----------------------------------------------------------------


def test_every_warning_must_be_verified_before_confirmation(first, provider, owner):
    provider.warnings = ("Sub jumlah pada Form A5 tidak cocok; periksa angka.",)
    procurement_id, vendor_id = owner
    document = upload(first, procurement_id, vendor_id, blank_pdf()).json()
    warnings = document["review"]["warnings"]
    assert [w["message"] for w in warnings] == list(provider.warnings)

    missing = confirm(first, document, 1)
    assert (missing.status_code, code(missing)) == (422, "REVIEW_VERIFICATION_REQUIRED")
    unknown = confirm(first, document, 1, [warnings[0]["id"], "w9"])
    assert code(unknown) == "REVIEW_ACKNOWLEDGEMENT_INVALID"

    review = confirm(first, document, 1, [warnings[0]["id"]]).json()["review"]
    assert review["status"] == "CONFIRMED"
    assert review["verified_issue_ids"] == [warnings[0]["id"]]
    # Confirming again, from a tab that did not verify, changes nothing.
    assert confirm(first, document, 1).json()["review"] == review


# --- manual figures ----------------------------------------------------------


def test_figures_are_typed_by_hand_when_reading_failed(first, provider, owner):
    provider.fail = True
    procurement_id, vendor_id = owner
    document = upload(first, procurement_id, vendor_id, blank_pdf()).json()
    review = document["review"]
    assert review["values"] == dict.fromkeys(FIVE)

    blank = confirm(first, document, 1)
    assert (blank.status_code, code(blank)) == (422, "REVIEW_VALUES_REQUIRED")

    saved = save(first, document, 1).json()["review"]
    assert saved["values"] == FIVE
    assert saved["corrected_fields"] == list(FIVE)
    # The warning that reading failed stays until verified.
    assert saved["warnings"] == review["warnings"] != []
    ids = [w["id"] for w in saved["warnings"]]
    assert confirm(first, document, 2, ids).json()["review"]["status"] == "CONFIRMED"


# --- Komponen Biaya ----------------------------------------------------------


def plain(table) -> Any:
    """The table as the page sends it back: values without their evidence."""
    if isinstance(table, dict):
        if set(table) == {"value", "quote", "page"}:
            return table["value"]
        return {k: plain(v) for k, v in table.items()}
    if isinstance(table, list):
        return [plain(x) for x in table]
    return table


@pytest.fixture
def tabled(first, provider, owner):
    provider.candidate = WITH_TABLE
    procurement_id, _ = owner
    vendor = first.post(
        f"/api/procurements/{procurement_id}/vendors", json={"name": "PT Dua"}
    ).json()
    response = upload(first, procurement_id, vendor["id"], blank_pdf(marker="dua"))
    assert response.status_code == 201, response.text
    return response.json()


def test_with_a_table_hpb_and_hpj_are_its_computed_sub_jumlah(tabled):
    review = tabled["review"]
    assert review["values"]["hpb"] == "800000"
    assert review["values"]["hpj"] == "200000"
    assert review["komponen_biaya"] == plain(TABLE)
    # Rp3 off on one line: no warning.
    assert review["warnings"] == []


def test_correcting_a_cost_line_recomputes_hpb_and_warns_beyond_rp5(first, tabled):
    table = plain(TABLE)
    table["goods"][0]["domestic"] = "400100"
    response = save(first, tabled, 1, table=table, hpb="1", hpj="1", knb="50")
    assert response.status_code == 200, response.text
    review = response.json()["review"]
    assert review["values"]["hpb"] == "800100"
    assert review["values"]["hpj"] == "200000"
    assert review["komponen_biaya"]["goods"][0]["domestic"] == "400100"
    assert review["corrected_fields"] == ["hpb", "komponen_biaya"]
    assert [w["message"] for w in review["warnings"]] == [
        "Biaya Total Biaya Material Langsung: tercetak Rp700.000, "
        "hasil hitung Rp700.100.",
        "Biaya Dalam Negeri sub jumlah Barang: tercetak Rp500.000, "
        "hasil hitung Rp500.100.",
        "Biaya Total sub jumlah Barang: tercetak Rp800.000, hasil hitung Rp800.100.",
        "Biaya Dalam Negeri jumlah barang dan jasa: tercetak Rp700.000, "
        "hasil hitung Rp700.100.",
        "Biaya Total jumlah barang dan jasa: tercetak Rp1.000.000, "
        "hasil hitung Rp1.000.100.",
        "Jumlah Nilai Penawaran: tercetak Rp1.000.050, hasil hitung Rp1.000.150.",
    ]
    assert code(confirm(first, tabled, 2)) == "REVIEW_VERIFICATION_REQUIRED"
    ids = [w["id"] for w in review["warnings"]]
    assert confirm(first, tabled, 2, ids).json()["review"]["status"] == "CONFIRMED"


@pytest.mark.parametrize(
    "change",
    [
        lambda t: t["goods"][0].update(total="700100"),
        lambda t: t["goods"][0].update(name="Biaya Lain"),
        lambda t: t["printed"].update(offer_total="1"),
        lambda t: t["services"].pop(),
    ],
)
def test_printed_figures_of_the_table_cannot_be_corrected(first, tabled, change):
    table = plain(TABLE)
    change(table)
    response = save(first, tabled, 1, table=table)
    assert (response.status_code, code(response)) == (422, "PRINTED_TABLE")


def test_a_table_cannot_be_added_or_dropped(first, document, tabled):
    added = save(first, document, 1, table=plain(TABLE))
    assert code(added) == "PRINTED_TABLE"
    dropped = save(first, tabled, 1)
    assert code(dropped) == "PRINTED_TABLE"


def test_a_table_with_an_unread_figure_is_not_used(first, provider, owner):
    raw = WITH_TABLE.model_dump(mode="json")
    raw["komponen_biaya"]["goods"][1]["foreign"]["value"] = None
    provider.candidate = FormA5Candidate.model_validate(raw)
    procurement_id, vendor_id = owner
    document = upload(first, procurement_id, vendor_id, blank_pdf()).json()
    review = document["review"]
    assert review["komponen_biaya"] is None
    assert review["values"]["hpb"] == "800001"
    assert [w["message"] for w in review["warnings"]] == [
        "Tabel Komponen Biaya belum dapat dibaca; periksa Form A5."
    ]
    # The review goes on with the five figures alone.
    assert code(save(first, document, 1, table=plain(TABLE))) == "PRINTED_TABLE"
    assert save(first, document, 1, hpb="800001").status_code == 200


# --- removal -----------------------------------------------------------------


def test_removing_marks_the_document_and_keeps_its_file_and_review(
    first, second, document, owner
):
    confirm(first, document, 1)
    response = second.delete(path(document), params={"expected_revision": 1})
    assert response.status_code == 200, response.text
    removed = response.json()
    assert removed["removed_at"] is not None
    assert removed["review"]["status"] == "CONFIRMED"

    latest = activities(first)[0]
    assert (latest["type"], latest["summary"]) == (
        "REMOVED",
        "Form A5.pdf dihapus dari vendor",
    )
    assert latest["actor"]["name"] == "Raka Evaluator"
    assert first.get(path(document, "/content")).status_code == 200
    assert first.get(path(document)).json() == removed

    for refused in (
        save(first, document, 1, hpb="1"),
        confirm(first, document, 1),
        first.delete(path(document), params={"expected_revision": 1}),
    ):
        assert (refused.status_code, code(refused)) == (409, "DOCUMENT_REMOVED")

    # The Vendor takes a new Form A5, which starts its own review.
    procurement_id, vendor_id = owner
    again = upload(first, procurement_id, vendor_id, blank_pdf(marker="baru"))
    assert again.status_code == 201, again.text
    assert again.json()["review"]["revision"] == 1


def test_a_replaced_form_a5_is_no_longer_reviewed(first, document, owner):
    procurement_id, vendor_id = owner
    upload(
        first,
        procurement_id,
        vendor_id,
        blank_pdf(marker="baru"),
        replaces=document["id"],
    )
    refused = save(first, document, 1, hpb="1")
    assert (refused.status_code, code(refused)) == (409, "DOCUMENT_REPLACED")


# --- scope -------------------------------------------------------------------


def test_review_routes_need_a_session_and_a_known_document(application, document):
    with TestClient(application, base_url=HTTPS) as anonymous:
        assert anonymous.get(path(document, "/review")).status_code == 401
        assert save(anonymous, document, 1).status_code == 401
        assert confirm(anonymous, document, 1).status_code == 401
        assert (
            anonymous.delete(
                path(document), params={"expected_revision": 1}
            ).status_code
            == 401
        )


def test_an_unknown_document_is_not_found(first, document):
    other = {**document, "id": "00000000-0000-4000-8000-000000000000"}
    assert save(first, other, 1).status_code == 404
    assert first.get(path(other, "/review")).status_code == 404


def test_a_form_a5_kept_before_reviews_were_stored_starts_at_revision_one(
    first, database, document
):
    with database.transaction() as db:
        db.execute(delete(FormA5ReviewRow))
    assert first.get(path(document)).json()["review"] == document["review"] | {
        "updated_at": None,
        "updated_by": None,
    }
    review = save(first, document, 1, hpb="1100").json()["review"]
    assert review["revision"] == 2
