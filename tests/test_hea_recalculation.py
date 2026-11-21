# ruff: noqa: F811  (the fixtures imported from test_hea_stored)
"""Hasil Evaluasi HEA brought up to date by the command that changes its inputs.

As in the frontend's mock runtime (`refreshHEA`), confirming new Preferensi,
confirming or removing a Form A5, and adding a Vendor recalculate HEA from
every confirmed current Form A5 of the Pengadaan, in the same transaction as
the command: both are saved or neither is. Nothing is calculated without
confirmed Preferensi or a confirmed Form A5, and the same inputs record
nothing new. Every figure here is invented.
"""

import pytest
from fastapi.testclient import TestClient

from app.modules.hea.application import stored
from tests.test_hea_stored import (  # noqa: F401  (fixtures)
    DUA,
    SATU,
    activities,
    add_vendor,
    application,
    doc_path,
    evaluate,
    first,
    form_a5,
    preferences,
    procurement,
    second,
    selection,
)
from tests.test_stored_documents import HTTPS, PROCUREMENT


def results(client, procurement_id) -> list[dict]:
    """Newest first."""
    return client.get(f"/api/procurements/{procurement_id}/hea/evaluations").json()[
        "items"
    ]


def ranked(result) -> list[str]:
    return [r["vendor_name"] for r in result["results"]]


def excluded(result) -> list[str]:
    return [e["vendor_name"] for e in result["snapshot"]["excluded"]]


def confirm(client, document) -> dict:
    review = document["review"]
    response = client.post(
        doc_path(document, "/review/confirmation"),
        json={
            "expected_revision": review["revision"],
            "verified_issue_ids": [w["id"] for w in review["warnings"]],
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_confirming_preferensi_calculates_from_the_confirmed_form_a5(
    first, procurement
):
    satu = add_vendor(first, procurement, "PT Satu")
    dua = add_vendor(first, procurement, "PT Dua")
    form_a5(first, procurement, satu, SATU)
    form_a5(first, procurement, dua, DUA, confirm=False)
    saved = preferences(first, procurement, 0, "0.25", "0.075", confirm=False)
    # Typed Preferensi are not confirmed yet: nothing is calculated.
    assert results(first, procurement) == []

    response = first.post(
        f"/api/procurements/{procurement}/hea/preferences/confirmation",
        json={"expected_revision": saved["revision"]},
    )
    assert response.status_code == 200, response.text
    (result,) = results(first, procurement)
    assert result["status"] == "PARTIAL"
    assert ranked(result) == ["PT Satu"]
    assert excluded(result) == ["PT Dua"]
    assert result["created_by"]["name"] == "Dewi Evaluator"
    assert [a["summary"] for a in activities(first)[:2]] == [
        "Evaluasi HEA selesai",
        "Preferensi pengadaan dikonfirmasi",
    ]

    # Confirming again changes nothing, so nothing is calculated.
    again = first.post(
        f"/api/procurements/{procurement}/hea/preferences/confirmation",
        json={"expected_revision": saved["revision"]},
    )
    assert again.status_code == 200
    assert len(results(first, procurement)) == 1


def test_confirming_preferensi_without_a_confirmed_form_a5_calculates_nothing(
    first, procurement
):
    vendor = add_vendor(first, procurement, "PT Satu")
    form_a5(first, procurement, vendor, SATU, confirm=False)
    preferences(first, procurement, 0, "0.25", "0.075")
    assert results(first, procurement) == []


def test_confirming_a_form_a5_calculates_with_it(first, procurement):
    satu = add_vendor(first, procurement, "PT Satu")
    dua = add_vendor(first, procurement, "PT Dua")
    form_a5(first, procurement, satu, SATU)
    preferences(first, procurement, 0, "0.25", "0.075")
    assert [excluded(r) for r in results(first, procurement)] == [["PT Dua"]]

    document = form_a5(first, procurement, dua, DUA, confirm=False)
    assert len(results(first, procurement)) == 1
    confirm(first, document)
    newest, _ = results(first, procurement)
    assert newest["status"] == "COMPLETE"
    assert sorted(ranked(newest)) == ["PT Dua", "PT Satu"]

    # The same confirmation again is no change and records nothing.
    confirm(first, document)
    assert len(results(first, procurement)) == 2


def test_confirming_a_form_a5_without_confirmed_preferensi_calculates_nothing(
    first, procurement
):
    vendor = add_vendor(first, procurement, "PT Satu")
    preferences(first, procurement, 0, "0.25", "0.075", confirm=False)
    form_a5(first, procurement, vendor, SATU)
    assert results(first, procurement) == []


def test_removing_a_form_a5_calculates_without_it(first, procurement):
    satu = add_vendor(first, procurement, "PT Satu")
    dua = add_vendor(first, procurement, "PT Dua")
    a = form_a5(first, procurement, satu, SATU)
    b = form_a5(first, procurement, dua, DUA)
    preferences(first, procurement, 0, "0.25", "0.075")
    assert len(results(first, procurement)) == 1

    response = first.delete(
        doc_path(b), params={"expected_revision": b["review"]["revision"]}
    )
    assert response.status_code == 200, response.text
    newest, _ = results(first, procurement)
    assert ranked(newest) == ["PT Satu"] and excluded(newest) == ["PT Dua"]

    # Without any confirmed Form A5 left there is nothing to calculate; the
    # latest result stays as it was.
    response = first.delete(
        doc_path(a), params={"expected_revision": a["review"]["revision"]}
    )
    assert response.status_code == 200, response.text
    assert len(results(first, procurement)) == 2


def test_adding_a_vendor_calculates_with_the_vendor_left_out(first, procurement):
    satu = add_vendor(first, procurement, "PT Satu")
    form_a5(first, procurement, satu, SATU)
    preferences(first, procurement, 0, "0.25", "0.075")
    add_vendor(first, procurement, "PT Belum Unggah")
    newest, _ = results(first, procurement)
    assert newest["status"] == "PARTIAL"
    assert excluded(newest) == ["PT Belum Unggah"]


def test_the_calculation_uses_what_the_server_holds_not_what_the_page_saw(
    first, second, procurement
):
    """A tab that did not see another Akun's Form A5 still gets a result with it."""
    satu = add_vendor(first, procurement, "PT Satu")
    dua = add_vendor(first, procurement, "PT Dua")
    preferences(first, procurement, 0, "0.25", "0.075")
    form_a5(second, procurement, dua, DUA)
    form_a5(first, procurement, satu, SATU)
    newest = results(first, procurement)[0]
    assert newest["status"] == "COMPLETE"
    assert sorted(ranked(newest)) == ["PT Dua", "PT Satu"]
    assert newest["created_by"]["name"] == "Dewi Evaluator"


def test_a_calculation_after_the_command_has_the_same_result(first, procurement):
    """Asking for the same inputs afterwards gives the result already saved."""
    satu = add_vendor(first, procurement, "PT Satu")
    dua = add_vendor(first, procurement, "PT Dua")
    a = form_a5(first, procurement, satu, SATU)
    b = form_a5(first, procurement, dua, DUA)
    prefs = preferences(first, procurement, 0, "0.25", "0.075")
    (saved,) = results(first, procurement)
    response = evaluate(first, procurement, prefs["revision"], selection(a, b))
    assert response.status_code == 200
    assert response.json() == saved
    assert [a["type"] for a in activities(first)].count("EVALUATED") == 1


@pytest.fixture
def failing(application, session_for, monkeypatch):
    """A tab whose next calculation fails unexpectedly."""

    def broken(*_args, **_kwargs):
        raise RuntimeError("synthetic calculation fault")

    with TestClient(
        application, base_url=HTTPS, raise_server_exceptions=False
    ) as client:
        session_for(client, name="Sari Evaluator")
        yield client, lambda: monkeypatch.setattr(stored, "evaluate_vendors", broken)


def test_a_failed_calculation_leaves_the_command_unsaved(first, procurement, failing):
    client, break_calculation = failing
    satu = add_vendor(first, procurement, "PT Satu")
    dua = add_vendor(first, procurement, "PT Dua")
    form_a5(first, procurement, satu, SATU)
    confirmed = form_a5(first, procurement, dua, DUA)
    tiga = add_vendor(first, procurement, "PT Tiga")
    pending = form_a5(first, procurement, tiga, DUA, confirm=False)
    preferences(first, procurement, 0, "0.25", "0.075")
    assert len(results(first, procurement)) == 1
    before = activities(first)
    break_calculation()

    review = pending["review"]
    response = client.post(
        doc_path(pending, "/review/confirmation"),
        json={"expected_revision": review["revision"], "verified_issue_ids": []},
    )
    assert response.status_code == 500
    document = first.get(doc_path(pending)).json()
    assert document["review"]["status"] != "CONFIRMED"

    response = client.delete(
        doc_path(confirmed),
        params={"expected_revision": confirmed["review"]["revision"]},
    )
    assert response.status_code == 500
    assert first.get(doc_path(confirmed)).json()["removed_at"] is None

    response = client.post(
        f"/api/procurements/{procurement}/vendors", json={"name": "PT Empat"}
    )
    assert response.status_code == 500
    vendors = first.get(f"/api/procurements/{procurement}").json()["vendors"]
    assert [v["name"] for v in vendors] == ["PT Satu", "PT Dua", "PT Tiga"]

    assert len(results(first, procurement)) == 1
    assert activities(first) == before


def test_a_failed_calculation_leaves_new_preferensi_unconfirmed(
    first, procurement, failing
):
    client, break_calculation = failing
    vendor = add_vendor(first, procurement, "PT Satu")
    form_a5(first, procurement, vendor, SATU)
    saved = preferences(first, procurement, 0, "0.25", "0.075", confirm=False)
    break_calculation()
    response = client.post(
        f"/api/procurements/{procurement}/hea/preferences/confirmation",
        json={"expected_revision": saved["revision"]},
    )
    assert response.status_code == 500
    read = first.get(f"/api/procurements/{procurement}/hea/preferences").json()
    assert read["confirmed"] is False
    assert results(first, procurement) == []


def test_other_pengadaan_are_not_calculated(first, procurement):
    elsewhere = first.post(
        "/api/procurements", json={**PROCUREMENT, "number": "PRC-2026-998"}
    ).json()["id"]
    vendor = add_vendor(first, elsewhere, "PT Lain")
    form_a5(first, elsewhere, vendor, SATU)
    preferences(first, elsewhere, 0, "0.25", "0.075")
    satu = add_vendor(first, procurement, "PT Satu")
    form_a5(first, procurement, satu, SATU)
    preferences(first, procurement, 0, "0.25", "0.075")
    assert [ranked(r) for r in results(first, procurement)] == [["PT Satu"]]
    assert [ranked(r) for r in results(first, elsewhere)] == [["PT Lain"]]
