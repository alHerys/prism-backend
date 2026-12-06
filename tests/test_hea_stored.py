"""Preferensi and Hasil Evaluasi HEA through the HTTP API, against PostgreSQL.

The behaviour follows the frontend (`local/evaluations/hea.ts`): Preferensi
are typed and confirmed per Pengadaan without defaults, only confirmed current
Form A5 are calculated, Vendors without one make a Peringkat Parsial, and a
saved result never changes. Every figure here is invented.
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.modules.extraction.contracts import ProviderOutput
from tests.test_accounts import run_cli
from tests.test_stored_documents import CANDIDATE, HTTPS, PROCUREMENT, blank_pdf, code
from tests.test_stored_documents import upload as upload_pdf

PASSWORD = "uji-sintetis-hea-0001"


class Provider:
    name = "fake"

    async def extract(self, content: bytes) -> ProviderOutput:
        return ProviderOutput(candidate=CANDIDATE, warnings=())


@pytest.fixture
def application(database, tmp_path):
    return create_app(
        Settings(_env_file=None, upload_root=tmp_path / "runtime"),  # pyright: ignore[reportCallIssue]
        database=database,
        form_a5_provider=Provider(),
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
def procurement(first) -> str:
    response = first.post("/api/procurements", json=PROCUREMENT)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def figures(hpb, hpj, knb, goods, services) -> dict[str, str]:
    return {
        "hpb": hpb,
        "hpj": hpj,
        "knb": knb,
        "tkdn_barang": goods,
        "tkdn_jasa": services,
    }


SATU = figures("1000000000", "400000000", "5000000", "0.5", "0.4")
DUA = figures("950000000", "420000000", "2000000", "0.3", "0.35")


def add_vendor(client, procurement_id: str, name: str) -> str:
    response = client.post(
        f"/api/procurements/{procurement_id}/vendors", json={"name": name}
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def doc_path(document: dict[str, Any], suffix: str = "") -> str:
    return (
        f"/api/procurements/{document['procurement_id']}"
        f"/documents/{document['id']}{suffix}"
    )


def form_a5(client, procurement_id, vendor_id, values, *, confirm=True) -> dict:
    """Uploads a Form A5, saves the reviewed figures and confirms them."""
    response = upload_pdf(
        client,
        procurement_id,
        vendor_id,
        blank_pdf(marker=vendor_id),
        name=f"{vendor_id}.pdf",
    )
    assert response.status_code == 201, response.text
    document = response.json()
    response = client.put(
        doc_path(document, "/review"),
        json={"expected_revision": 1, "values": values},
    )
    assert response.status_code == 200, response.text
    document = response.json()
    if confirm:
        review = document["review"]
        response = client.post(
            doc_path(document, "/review/confirmation"),
            json={
                "expected_revision": review["revision"],
                "verified_issue_ids": [w["id"] for w in review["warnings"]],
            },
        )
        assert response.status_code == 200, response.text
        document = response.json()
    return document


def preferences(client, procurement_id, revision, goods, services, *, confirm=True):
    base = f"/api/procurements/{procurement_id}/hea/preferences"
    response = client.put(
        base,
        json={
            "expected_revision": revision,
            "preferensi_barang": goods,
            "preferensi_jasa": services,
        },
    )
    assert response.status_code == 200, response.text
    saved = response.json()
    if not confirm:
        return saved
    response = client.post(
        base + "/confirmation", json={"expected_revision": saved["revision"]}
    )
    assert response.status_code == 200, response.text
    return response.json()


def selection(*documents) -> list[dict]:
    return [
        {"document_id": d["id"], "expected_revision": d["review"]["revision"]}
        for d in documents
    ]


def evaluate(client, procurement_id, revision, documents):
    return client.post(
        f"/api/procurements/{procurement_id}/hea/evaluations",
        json={"expected_preferences_revision": revision, "documents": documents},
    )


def activities(client) -> list[dict]:
    return client.get("/api/activities").json()["items"]


# --- full flow ---------------------------------------------------------------


def test_signed_in_evaluator_goes_from_pengadaan_to_a_hasil_evaluasi(
    application, database
):
    accounts = application.state.account_service
    for name, email in (
        ("Dewi Anggraini", "dewi@contoh.test"),
        ("Raka", "raka@contoh.test"),
    ):
        assert (
            run_cli(
                database,
                accounts,
                "create-member",
                "--name",
                name,
                "--email",
                email,
                passwords=(PASSWORD, PASSWORD),
            )
            == 0
        )
    with TestClient(application, base_url=HTTPS) as client:
        signed_in = client.post(
            "/api/sign-in",
            json={"identifier": "dewi@contoh.test", "password": PASSWORD},
        ).json()
        assert signed_in["status"] == "SIGNED_IN"
        procurement_id = client.post("/api/procurements", json=PROCUREMENT).json()["id"]
        satu = add_vendor(client, procurement_id, "PT Satu Sintetis")
        dua = add_vendor(client, procurement_id, "PT Dua Sintetis")
        a = form_a5(client, procurement_id, satu, SATU)
        b = form_a5(client, procurement_id, dua, DUA)

        prefs = client.get(f"/api/procurements/{procurement_id}/hea/preferences").json()
        assert prefs["revision"] == 0
        assert prefs["preferensi_barang"] is None and prefs["confirmed"] is False
        prefs = preferences(client, procurement_id, 0, "0.25", "0.075")
        assert prefs["confirmed"] and prefs["confirmed_by"]["name"] == "Dewi Anggraini"

        # Confirming the Preferensi calculated already; the same inputs give
        # that result back.
        response = evaluate(client, procurement_id, prefs["revision"], selection(a, b))
        assert response.status_code == 200, response.text
        result = response.json()

    assert result["status"] == "COMPLETE"
    assert result["created_by"]["name"] == "Dewi Anggraini"
    assert [r["vendor_name"] for r in result["results"]] == [
        "PT Satu Sintetis",
        "PT Dua Sintetis",
    ]
    satu_row = result["results"][0]
    # kp barang 0.5 × 0.25, kp jasa 0.4 × 0.075 (both above the thresholds).
    assert satu_row["kp_barang"] == "0.125" and satu_row["kp_jasa"] == "0.03"
    assert satu_row["total"] == "1400000000"
    assert satu_row["hea_display"] == "1282238403"
    assert [r["rank"] for r in result["results"]] == [1, 2]

    with TestClient(application, base_url=HTTPS) as other:
        assert (
            other.post(
                "/api/sign-in",
                json={"identifier": "raka@contoh.test", "password": PASSWORD},
            ).json()["status"]
            == "SIGNED_IN"
        )
        listed = other.get("/api/hea/evaluations").json()["items"]
        assert listed == [result]
        read = other.get(
            f"/api/procurements/{procurement_id}/hea/evaluations/{result['id']}"
        ).json()
        assert read == result
        latest = activities(other)[0]
        assert (latest["type"], latest["module"]) == ("EVALUATED", "HEA")
        assert latest["summary"] == "Evaluasi HEA selesai"
        assert latest["snapshot_id"] == result["id"]
        assert latest["actor"]["name"] == "Dewi Anggraini"


def test_the_frozen_copy_names_every_input(first, procurement):
    vendor = add_vendor(first, procurement, "PT Satu")
    document = form_a5(first, procurement, vendor, SATU)
    prefs = preferences(first, procurement, 0, "0.25", "0.075")
    result = evaluate(first, procurement, prefs["revision"], selection(document)).json()
    snapshot = result["snapshot"]
    created = first.get(f"/api/procurements/{procurement}").json()
    assert snapshot["procurement"]["number"] == created["number"]
    assert snapshot["preferences"]["revision"] == 1
    assert snapshot["preferences"]["preferensi_barang"] == "0.25"
    assert snapshot["preferences"]["confirmed_by"]["name"] == "Dewi Evaluator"
    assert snapshot["policy"]["policy_id"] == "hea-sample-v1"
    assert snapshot["policy"]["status"] == "provisional"
    assert snapshot["policy"]["min_tkdn_barang"] == "0.25"
    assert snapshot["policy"]["min_tkdn_jasa"] == "0.3"
    (frozen,) = snapshot["documents"]
    assert frozen["document_id"] == document["id"]
    assert frozen["original_filename"] == document["original_filename"]
    assert frozen["sha256"] == document["sha256"]
    assert frozen["review"] == document["review"]
    assert snapshot["results"] == result["results"]
    assert snapshot["excluded"] == []


# --- Preferensi --------------------------------------------------------------


def test_preferensi_are_typed_confirmed_and_seen_by_another_akun(
    first, second, procurement
):
    base = f"/api/procurements/{procurement}/hea/preferences"
    saved = preferences(first, procurement, 0, "0.10", "0.05", confirm=False)
    assert saved["revision"] == 1 and saved["confirmed"] is False
    assert saved["preferensi_barang"] == "0.1"
    assert second.get(base).json() == saved
    assert activities(first)[0]["summary"] == "Preferensi pengadaan diperbarui"

    # The same values again change nothing.
    again = preferences(first, procurement, 1, "0.1", "0.050", confirm=False)
    assert again == saved

    confirmed = second.post(base + "/confirmation", json={"expected_revision": 1})
    assert confirmed.status_code == 200
    assert confirmed.json()["confirmed_by"]["name"] == "Raka Evaluator"
    latest = activities(first)[0]
    assert (latest["type"], latest["summary"]) == (
        "CONFIRMED",
        "Preferensi pengadaan dikonfirmasi",
    )
    assert first.get("/api/hea/preferences").json()["items"] == [confirmed.json()]

    # Other values undo the confirmation.
    changed = preferences(first, procurement, 1, "0.2", "0.05", confirm=False)
    assert changed["revision"] == 2 and changed["confirmed"] is False


def test_preferensi_refusals(first, second, procurement):
    base = f"/api/procurements/{procurement}/hea/preferences"
    response = first.post(base + "/confirmation", json={"expected_revision": 0})
    assert (response.status_code, code(response)) == (422, "PREFERENCES_REQUIRED")
    for goods in ("1.01", "-0.1", "abc", "", "1e-2"):
        response = first.put(
            base,
            json={
                "expected_revision": 0,
                "preferensi_barang": goods,
                "preferensi_jasa": "0.05",
            },
        )
        assert (response.status_code, code(response)) == (422, "INVALID_VALUE"), goods
        assert response.json()["error"]["issues"][0]["field"] == "preferensi_barang"
    preferences(first, procurement, 0, "0.1", "0.05", confirm=False)
    stale = second.put(
        base,
        json={
            "expected_revision": 0,
            "preferensi_barang": "0.3",
            "preferensi_jasa": "0",
        },
    )
    assert (stale.status_code, code(stale)) == (409, "STALE_REVISION")
    stale = second.post(base + "/confirmation", json={"expected_revision": 0})
    assert (stale.status_code, code(stale)) == (409, "STALE_REVISION")
    missing = first.get(
        "/api/procurements/00000000-0000-0000-0000-000000000000/hea/preferences"
    )
    assert (missing.status_code, code(missing)) == (404, "PROCUREMENT_NOT_FOUND")


# --- calculating -------------------------------------------------------------


@pytest.fixture
def two(first, procurement):
    satu = add_vendor(first, procurement, "PT Satu")
    dua = add_vendor(first, procurement, "PT Dua")
    return form_a5(first, procurement, satu, SATU), form_a5(
        first, procurement, dua, DUA
    )


def test_calculating_needs_confirmed_preferensi(first, procurement, two):
    response = evaluate(first, procurement, 0, selection(*two))
    assert (response.status_code, code(response)) == (422, "PREFERENCES_REQUIRED")
    preferences(first, procurement, 0, "0.25", "0.075", confirm=False)
    response = evaluate(first, procurement, 1, selection(*two))
    assert (response.status_code, code(response)) == (422, "PREFERENCES_REQUIRED")


def test_calculating_checks_the_revisions_it_was_based_on(
    first, second, procurement, two
):
    a, b = two
    preferences(first, procurement, 0, "0.25", "0.075")
    # Another Akun changed the Preferensi since.
    preferences(second, procurement, 1, "0.2", "0.075")
    response = evaluate(first, procurement, 1, selection(a, b))
    assert (response.status_code, code(response)) == (409, "STALE_REVISION")
    second.post(
        f"/api/procurements/{procurement}/hea/preferences/confirmation",
        json={"expected_revision": 2},
    )
    # Another Akun corrected a Form A5 since.
    corrected = second.put(
        doc_path(a, "/review"),
        json={
            "expected_revision": a["review"]["revision"],
            "values": {**SATU, "knb": "6000000"},
        },
    )
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["review"]["revision"] == a["review"]["revision"] + 1
    response = evaluate(first, procurement, 2, selection(a, b))
    assert (response.status_code, code(response)) == (409, "STALE_REVISION")
    # At its new revision it is not confirmed yet.
    response = evaluate(first, procurement, 2, selection(corrected.json(), b))
    assert (response.status_code, code(response)) == (422, "CONFIRMATION_REQUIRED")
    # Only the two Preferensi confirmations recorded a result.
    listed = first.get("/api/hea/evaluations").json()["items"]
    assert [e["snapshot"]["preferences"]["revision"] for e in listed] == [2, 1]


def test_only_current_confirmed_form_a5_are_calculated(first, procurement):
    prefs = preferences(first, procurement, 0, "0.25", "0.075")
    vendor = add_vendor(first, procurement, "PT Satu")
    unconfirmed = form_a5(first, procurement, vendor, SATU, confirm=False)
    response = evaluate(first, procurement, prefs["revision"], selection(unconfirmed))
    assert (response.status_code, code(response)) == (422, "CONFIRMATION_REQUIRED")

    other = add_vendor(first, procurement, "PT Dua")
    removed = form_a5(first, procurement, other, DUA)
    deleted = first.delete(
        doc_path(removed), params={"expected_revision": removed["review"]["revision"]}
    )
    assert deleted.status_code == 200, deleted.text
    response = evaluate(first, procurement, prefs["revision"], selection(removed))
    assert (response.status_code, code(response)) == (409, "DOCUMENT_REMOVED")

    response = evaluate(first, procurement, prefs["revision"], [])
    assert (response.status_code, code(response)) == (422, "DOCUMENTS_REQUIRED")

    third = add_vendor(first, procurement, "PT Tiga")
    replaced = form_a5(first, procurement, third, DUA)
    replacement = upload_pdf(
        first,
        procurement,
        third,
        blank_pdf(marker="pengganti"),
        replaces=replaced["id"],
    )
    assert replacement.status_code == 201, replacement.text
    response = evaluate(first, procurement, prefs["revision"], selection(replaced))
    assert (response.status_code, code(response)) == (409, "DOCUMENT_REPLACED")

    elsewhere = first.post("/api/procurements", json=PROCUREMENT).json()["id"]
    other_prefs = preferences(first, elsewhere, 0, "0.25", "0.075")
    response = evaluate(first, elsewhere, other_prefs["revision"], selection(replaced))
    assert (response.status_code, code(response)) == (404, "DOCUMENT_NOT_FOUND")


def test_vendors_without_a_selected_form_a5_make_a_peringkat_parsial(
    first, procurement, two
):
    a, _ = two
    add_vendor(first, procurement, "PT Belum Unggah")
    prefs = preferences(first, procurement, 0, "0.25", "0.075")
    response = evaluate(first, procurement, prefs["revision"], selection(a))
    assert response.status_code == 201, response.text
    result = response.json()
    assert result["status"] == "PARTIAL"
    assert [r["vendor_name"] for r in result["results"]] == ["PT Satu"]
    assert [
        (e["vendor_name"], e["reason"]) for e in result["snapshot"]["excluded"]
    ] == [("PT Dua", "NOT_SELECTED"), ("PT Belum Unggah", "NOT_SELECTED")]


def test_the_same_inputs_give_the_latest_result_back(first, second, procurement, two):
    prefs = preferences(first, procurement, 0, "0.25", "0.075")
    # Confirming the Preferensi calculated already.
    created = evaluate(first, procurement, prefs["revision"], selection(*two))
    assert created.status_code == 200
    again = evaluate(second, procurement, prefs["revision"], selection(*reversed(two)))
    assert again.status_code == 200
    assert again.json() == created.json()
    assert len(first.get("/api/hea/evaluations").json()["items"]) == 1
    assert [a["type"] for a in activities(first)].count("EVALUATED") == 1


def test_an_old_result_stays_as_it_was_after_its_form_a5_is_corrected(
    first, second, procurement, two
):
    a, b = two
    prefs = preferences(first, procurement, 0, "0.25", "0.075")
    old = evaluate(first, procurement, prefs["revision"], selection(a, b)).json()

    corrected = second.put(
        doc_path(a, "/review"),
        json={
            "expected_revision": a["review"]["revision"],
            "values": {**SATU, "hpb": "800000000"},
        },
    ).json()
    corrected = second.post(
        doc_path(a, "/review/confirmation"),
        json={
            "expected_revision": corrected["review"]["revision"],
            "verified_issue_ids": [],
        },
    ).json()
    newer = preferences(second, procurement, 1, "0.2", "0.075")
    # Each confirmation brought HEA up to date; this is the latest result.
    new = evaluate(second, procurement, newer["revision"], selection(corrected, b))
    assert new.status_code == 200, new.text

    listed = first.get(f"/api/procurements/{procurement}/hea/evaluations").json()[
        "items"
    ]
    assert len(listed) == 3
    assert listed[0]["id"] == new.json()["id"]
    assert listed[-1] == old
    assert listed[0]["created_by"]["name"] == "Raka Evaluator"
    assert old["snapshot"]["documents"][1]["review"]["values"]["hpb"] == "1000000000"


def test_an_export_is_noted_as_aktivitas(first, second, procurement, two):
    prefs = preferences(first, procurement, 0, "0.25", "0.075")
    result = evaluate(first, procurement, prefs["revision"], selection(*two)).json()
    response = second.post(
        f"/api/procurements/{procurement}/hea/evaluations/{result['id']}/exports"
    )
    assert response.status_code == 204
    latest = activities(first)[0]
    assert (latest["type"], latest["summary"]) == ("EXPORTED", "Laporan Excel dibuat")
    assert latest["snapshot_id"] == result["id"]
    assert latest["actor"]["name"] == "Raka Evaluator"
    missing = second.post(
        f"/api/procurements/{procurement}/hea/evaluations/"
        "00000000-0000-0000-0000-000000000000/exports"
    )
    assert (missing.status_code, code(missing)) == (404, "EVALUATION_NOT_FOUND")


def test_the_kind_of_download_names_the_aktivitas(first, second, procurement, two):
    prefs = preferences(first, procurement, 0, "0.25", "0.075")
    result = evaluate(first, procurement, prefs["revision"], selection(*two)).json()
    exports = f"/api/procurements/{procurement}/hea/evaluations/{result['id']}/exports"

    for body in ({}, {"kind": "EXCEL"}):
        assert first.post(exports, json=body).status_code == 204
        latest = activities(first)[0]
        assert (latest["type"], latest["summary"]) == (
            "EXPORTED",
            "Laporan Excel dibuat",
        ), body

    assert second.post(exports, json={"kind": "BERITA_ACARA"}).status_code == 204
    latest = activities(first)[0]
    assert (latest["module"], latest["type"], latest["summary"]) == (
        "HEA",
        "EXPORTED",
        "Berita Acara dibuat",
    )
    assert latest["actor"]["name"] == "Raka Evaluator"
    assert latest["procurement_id"] == procurement
    assert latest["snapshot_id"] == result["id"]

    before = len(activities(first))
    for body in ({"kind": "PDF"}, {"kind": "berita_acara"}, {"kind": None}):
        rejected = first.post(exports, json=body)
        assert (rejected.status_code, code(rejected)) == (
            422,
            "REQUEST_VALIDATION_FAILED",
        ), body
        assert rejected.json()["error"]["issues"][0]["field"] == "body.kind"
    unknown = first.post(exports, json={"kind": "EXCEL", "actor": "Orang Lain"})
    assert unknown.status_code == 422
    assert len(activities(first)) == before

    missing = second.post(
        f"/api/procurements/{procurement}/hea/evaluations/"
        "00000000-0000-0000-0000-000000000000/exports",
        json={"kind": "BERITA_ACARA"},
    )
    assert (missing.status_code, code(missing)) == (404, "EVALUATION_NOT_FOUND")
    elsewhere = second.post(
        "/api/procurements/00000000-0000-0000-0000-000000000000/hea/evaluations/"
        f"{result['id']}/exports",
        json={"kind": "BERITA_ACARA"},
    )
    assert (elsewhere.status_code, code(elsewhere)) == (404, "PROCUREMENT_NOT_FOUND")


def test_a_request_may_not_name_its_actor(first, procurement, two):
    prefs = preferences(first, procurement, 0, "0.25", "0.075")
    response = first.post(
        f"/api/procurements/{procurement}/hea/evaluations",
        json={
            "expected_preferences_revision": prefs["revision"],
            "documents": selection(*two),
            "actor": {"name": "Orang Lain"},
        },
    )
    assert response.status_code == 422


def test_hea_routes_need_a_session(application, procurement):
    with TestClient(application, base_url=HTTPS) as anonymous:
        for method, url in (
            ("GET", "/api/hea/preferences"),
            ("GET", "/api/hea/evaluations"),
            ("GET", f"/api/procurements/{procurement}/hea/preferences"),
            ("POST", f"/api/procurements/{procurement}/hea/evaluations"),
            (
                "POST",
                f"/api/procurements/{procurement}/hea/evaluations/"
                "00000000-0000-0000-0000-000000000000/exports",
            ),
        ):
            response = anonymous.request(method, url, json={})
            assert response.status_code == 401, url
