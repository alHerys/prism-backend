"""Server HEA against the approved browser calculator, case by case.

`fixtures/hea-equivalence.json` is written by the frontend test
`src/infrastructure/http/hea-equivalence.test.ts` from its synthetic Pengadaan
and a few edge cases (HPJ Rp0, TKDN at and below the thresholds, equal HEA, a
Vendor without a confirmed Form A5, half a rupiah). Each case goes through the
HTTP API here: Vendor, upload, review, confirm, Preferensi, calculate. The
server must give the same figures as text, the same whole-rupiah display, the
same ranks and order, and the same Vendors left out.
"""

import json
from pathlib import Path

import pytest

from tests.test_hea_stored import (  # noqa: F401  (fixtures)
    add_vendor,
    application,
    evaluate,
    first,
    form_a5,
    preferences,
    selection,
)
from tests.test_stored_documents import PROCUREMENT

CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "hea-equivalence.json").read_text()
)
FIELDS = {
    "total": "total",
    "tkdnCombined": "tkdn_gabungan",
    "kpb": "kp_barang",
    "kpj": "kp_jasa",
    "heGoods": "he_barang",
    "heServices": "he_jasa",
    "heCombined": "he_gabungan",
}


def rupiah(whole: str) -> str:
    """`roundedMoney` of the frontend for a whole-rupiah amount."""
    return "Rp" + f"{int(whole):,}".replace(",", ".")


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_server_hea_is_the_browser_calculators(first, case):  # noqa: F811
    procurement = first.post(
        "/api/procurements", json={**PROCUREMENT, "name": case["name"]}
    ).json()["id"]
    documents = []
    for vendor in case["vendors"]:
        vendor_id = add_vendor(first, procurement, vendor["name"])
        if vendor["values"] is not None:
            documents.append(form_a5(first, procurement, vendor_id, vendor["values"]))
    prefs = preferences(
        first,
        procurement,
        0,
        case["preferences"]["preferensi_barang"],
        case["preferences"]["preferensi_jasa"],
    )
    # Confirming the Preferensi calculated already; the same inputs give that
    # result back.
    response = evaluate(first, procurement, prefs["revision"], selection(*documents))
    assert response.status_code == 200, response.text
    result = response.json()
    expected = case["expected"]

    assert result["status"] == expected["status"]
    assert [e["vendor_name"] for e in result["snapshot"]["excluded"]] == expected[
        "excluded"
    ]
    actual_rows = [
        {
            "vendor": row["vendor_name"],
            "rank": row["rank"],
            "hea": row["hea"],
            "display": rupiah(row["hea_display"]),
            "calculation": {
                key: row[field]
                for key, field in FIELDS.items()
                if row[field] is not None
            },
        }
        for row in result["results"]
    ]
    assert actual_rows == expected["rows"]
    # Seri where the browser shows "· Seri": more than one Vendor on a rank.
    ranks = [row["rank"] for row in expected["rows"]]
    assert [row["tied"] for row in result["results"]] == [
        ranks.count(rank) > 1 for rank in ranks
    ]
