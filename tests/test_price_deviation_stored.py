# ruff: noqa: F811  (the fixtures imported from test_spreadsheet_documents)
"""Harga Timpang calculated on the server from confirmed OE and Rincian Penawaran.

The tables are invented, shaped as the browser's reader returns them.
"""

from decimal import Decimal

import pytest

from app.modules.price_deviation.domain.stored_calculation import Line, calculate
from tests.test_spreadsheet_documents import (  # noqa: F401 (fixtures)
    amount,
    application,
    confirm,
    first,
    owner,
    second,
    upload,
)

# --- the pure calculation ----------------------------------------------------


def line(row_id, number, description, *, kind="ITEM", parent=None, level=1, **extra):
    values = {
        k: Decimal(v) if isinstance(v, str) and k != "unit" else v
        for k, v in extra.items()
    }
    return Line(
        row_id=row_id,
        source_row=int(row_id.rsplit("r", 1)[-1]),
        parent_row_id=parent,
        level=level,
        number=number,
        kind=kind,
        description=description,
        **values,  # pyright: ignore[reportArgumentType]
    )


def bab(row_id, number, description):
    return line(row_id, number, description, kind="CATEGORY", level=0)


def run(oe, offer):
    return calculate(oe, offer, oe_name="OE.xlsx", offer_name="Penawaran.xlsx")


def components(outcome):
    return {
        (row["number"], row["category"]): row
        for row in outcome.rows
        if "classification" in row
    }


@pytest.mark.parametrize(
    ("offer", "ratio", "classification"),
    [
        ("125", "1.25", "TIMPANG"),  # PD-T01
        ("110", "1.10", "TIDAK_TIMPANG"),  # PD-T02: exactly 110%
        ("110.01", "1.1001", "TIMPANG"),
        ("100", "1.00", "TIDAK_TIMPANG"),  # PD-T03
        ("0", "0.00", "TIDAK_TIMPANG"),  # a confirmed zero offer
    ],
)
def test_an_offer_above_110_percent_of_the_oe_is_timpang(offer, ratio, classification):
    oe = [line("r1", "1", "Galian", unit="m3", volume="2", material="100")]
    bid = [line("r5", "1", "Galian", unit="m3", volume="2", material=offer)]
    row = components(run(oe, bid))["1", "MATERIAL"]
    assert (row["percentageAgainstOE"], row["classification"]) == (
        ratio,
        classification,
    )


def test_reference_examples_use_the_exact_ratio():
    # PD-T13, PD-T14 with the prices printed in the domain document.
    oe = [
        line(
            "r1",
            "1",
            "Cor K-175",
            unit="m3",
            material="1654557.01",
            services="304374.54",
        ),
        line("r2", "2", "Cor K-275", unit="m3", material="2199129.78"),
    ]
    bid = [
        line("r1", "1", "Cor K-175", unit="m3", material="2200000", services="250000"),
        line("r2", "2", "Cor K-275", unit="m3", material="2350000"),
    ]
    rows = components(run(oe, bid))
    assert rows["1", "MATERIAL"]["classification"] == "TIMPANG"
    assert rows["1", "MATERIAL"]["percentageAgainstOE"].startswith("1.32966")
    assert rows["1", "SERVICE"]["classification"] == "TIDAK_TIMPANG"  # PD-T04
    assert rows["2", "MATERIAL"]["classification"] == "TIDAK_TIMPANG"
    assert ("2", "SERVICE") not in rows


def test_pairs_by_numbering_and_uraian_not_by_row_position():
    # PD-T05: other order, other spacing and letter case.
    oe = [
        bab("r1", "I", "PERSIAPAN"),
        line("r2", "1.1", "Mobilisasi", parent="r1", unit="Ls", material="10"),
        line("r3", "1.2", "Direksi Keet", parent="r1", unit="Ls", material="10"),
    ]
    bid = [
        bab("r7", "I", "PERSIAPAN"),
        line("r8", "1.2", "direksi  keet ", parent="r7", unit="ls", material="20"),
        line("r9", "1.1", "Mobilisasi", parent="r7", unit="Ls", material="10"),
    ]
    outcome = run(oe, bid)
    rows = components(outcome)
    assert rows["1.1", "MATERIAL"]["classification"] == "TIDAK_TIMPANG"
    assert rows["1.2", "MATERIAL"]["classification"] == "TIMPANG"
    assert outcome.status == "COMPLETE"
    assert rows["1.2", "MATERIAL"]["source"] == (
        "OE.xlsx · baris 3 / Penawaran.xlsx · baris 8"
    )


def test_a_repeated_numbering_is_told_apart_by_its_heading():
    def table(prices):
        return [
            line("r1", "2.1", "Gudang", level=1),
            line("r2", "2.1.1", "Bekisting", parent="r1", level=2, material=prices[0]),
            line("r3", "2.1", "Tangki", level=1),
            line("r4", "2.1.1", "Bekisting", parent="r3", level=2, material=prices[1]),
        ]

    outcome = run(table(["100", "100"]), table(["100", "200"]))
    classes = [r["classification"] for r in outcome.rows if "classification" in r]
    assert classes == ["TIDAK_TIMPANG", "TIMPANG"]
    assert not outcome.unevaluated


def test_an_item_and_the_priced_rows_under_it_are_each_compared():
    def table(pipe, valve):
        pipe_size = {"unit": "m'", "volume": "180"}
        valve_size = {"unit": "bh", "volume": "4"}
        return [
            bab("r1", "2", "PERPIPAAN"),
            line("r2", "2.1", "Pipa", parent="r1", material="100", **pipe_size),
            # Rows "-" (no number): the same Uraian under two items.
            line("r3", "", "Pemasangan", parent="r2", services=pipe, **pipe_size),
            line("r4", "2.2", "Valve", parent="r1", material="900", **valve_size),
            line("r5", "", "Pemasangan", parent="r4", services=valve, **valve_size),
        ]

    outcome = run(table("10", "50"), table("10", "60"))

    classes = [
        (r.get("number"), r["description"], r["category"], r["classification"])
        for r in outcome.rows
        if "classification" in r
    ]
    assert classes == [
        ("2.1", "Pipa", "MATERIAL", "TIDAK_TIMPANG"),
        (None, "Pemasangan", "SERVICE", "TIDAK_TIMPANG"),
        ("2.2", "Valve", "MATERIAL", "TIDAK_TIMPANG"),
        # 60 / 50 = 120%.
        (None, "Pemasangan", "SERVICE", "TIMPANG"),
    ]
    assert not outcome.unevaluated
    # Each counted once: Material 180 x 100 + 4 x 900 = 21.600; Jasa
    # 180 x 10 + 4 x 50 = 2.000 against 180 x 10 + 4 x 60 = 2.040.
    assert outcome.summary["sections"]["2"] == {
        "oe": {"MATERIAL": "21600", "SERVICE": "2000"},
        "offer": {"MATERIAL": "21600", "SERVICE": "2040"},
    }


def test_lines_that_do_not_line_up_are_listed_not_guessed():
    oe = [
        line("r1", "1", "Galian", material="10"),
        line("r2", "2", "Urugan", material="10"),
        line("r3", "3", "Bekisting", parent="r9", material="10"),
        line("r4", "3", "Bekisting", parent="r9", material="10"),
    ]
    bid = [
        line("r1", "1", "Galian tanah", material="10"),  # PD-T07
        line("r3", "3", "Bekisting", parent="r9", material="10"),  # PD-T06
        line("r4", "3", "Bekisting", parent="r9", material="10"),
    ]
    outcome = run(oe, bid)
    assert outcome.classified == 0
    assert outcome.status == "PARTIAL"
    assert sorted((u.number, u.side, u.reason) for u in outcome.unevaluated) == [
        ("1", "OE", "ONLY_IN_OE"),
        ("1", "OFFER", "ONLY_IN_OFFER"),
        ("2", "OE", "ONLY_IN_OE"),
        ("3", "OE", "MULTIPLE_CANDIDATES"),
        ("3", "OE", "MULTIPLE_CANDIDATES"),
        ("3", "OFFER", "MULTIPLE_CANDIDATES"),
        ("3", "OFFER", "MULTIPLE_CANDIDATES"),
    ]


@pytest.mark.parametrize(
    ("oe_extra", "offer_extra", "reason"),
    [
        (
            {"unit": "m2", "material": "1"},
            {"unit": "m3", "material": "1"},
            "UNIT_DIFFERS",
        ),
        (
            {"volume": "2", "material": "1"},
            {"volume": "3", "material": "1"},
            "VOLUME_DIFFERS",
        ),
        ({"material": "0"}, {"material": "5"}, "OE_PRICE_ZERO"),  # PD-T08
        ({"material": "5"}, {}, "OFFER_PRICE_MISSING"),  # PD-T09
        ({"services": "5"}, {"material": "5", "services": "5"}, "OE_PRICE_MISSING"),
    ],
)
def test_a_pair_that_cannot_be_compared_is_left_out_with_its_reason(
    oe_extra, offer_extra, reason
):
    outcome = run(
        [line("r1", "1", "Galian", **oe_extra)],
        [line("r1", "1", "Galian", **offer_extra)],
    )
    assert [u.reason for u in outcome.unevaluated] == [reason]
    assert outcome.status == "PARTIAL"


def test_jumlah_harga_is_summed_per_bab_material_and_jasa_apart():
    oe = [
        bab("r1", "I", "PERSIAPAN"),
        line("r2", "1", "A", parent="r1", volume="2", material="10", services="5"),
        bab("r3", "II", "SIPIL"),
        line("r4", "2", "B", parent="r3", volume="0.5", material="100"),
    ]
    bid = [
        bab("r1", "I", "PERSIAPAN"),
        line("r2", "1", "A", parent="r1", volume="2", material="11", services="4"),
        bab("r3", "II", "SIPIL"),
        line("r4", "2", "B", parent="r3", volume="0.5", material="90"),
    ]
    summary = run(oe, bid).summary
    assert summary["sections"]["I"] == {
        "oe": {"MATERIAL": "20", "SERVICE": "10"},
        "offer": {"MATERIAL": "22", "SERVICE": "8"},
    }
    assert summary["totals"]["oe"] == {"MATERIAL": "70", "SERVICE": "10"}
    assert summary["combined"] == {"oe": "80", "offer": "75"}


# --- the API -----------------------------------------------------------------


def sheet(prices: dict[str, tuple[str | None, str | None]], *, extra=()):
    """An OE or Rincian Penawaran with one Bab and lines 1..n; price None is blank."""
    rows = [
        {
            "id": "T:r10",
            "sourceRow": 10,
            "level": 0,
            "number": "I",
            "description": "PEKERJAAN SIPIL",
            "descriptionCells": ["B10"],
            "kind": "CATEGORY",
            "scope": "SPLIT",
            "material": amount("BLANK", None, "G10"),
            "services": amount("BLANK", None, "H10"),
        }
    ]
    for index, (description, (material, services)) in enumerate(
        [*prices.items(), *extra], start=11
    ):

        def price(value, column, index=index):
            if value is None:
                return amount("BLANK", None, f"{column}{index}")
            return amount("VALUE", value, f"{column}{index}")

        rows.append(
            {
                "id": f"T:r{index}",
                "sourceRow": index,
                "parentId": "T:r10",
                "level": 1,
                "number": f"1.{index - 10}",
                "description": description,
                "descriptionCells": [f"B{index}"],
                "kind": "ITEM",
                "scope": "SPLIT",
                "material": amount("BLANK", None, f"G{index}"),
                "services": amount("BLANK", None, f"H{index}"),
                "unit": {"state": "VALUE", "value": "m3", "cell": f"D{index}"},
                "volume": amount("VALUE", "2", f"C{index}"),
                "unitPrice": {
                    "material": price(material, "E"),
                    "services": price(services, "F"),
                },
            }
        )
    return {"id": "T", "name": "T", "rows": rows, "warnings": []}


OE = sheet({"Galian": ("100", "50"), "Urugan": ("200", None)})
OFFER = sheet({"Galian": ("120", "50"), "Urugan": ("210", None)})


def evaluations(client, procurement_id):
    response = client.get(
        f"/api/procurements/{procurement_id}/price-deviation/evaluations"
    )
    assert response.status_code == 200, response.text
    return response.json()["items"]


def confirmed(client, procurement_id, **extra):
    document = upload(client, procurement_id, **extra).json()
    response = confirm(client, document, 1)
    assert response.status_code == 200, response.text
    return document


def test_confirming_both_sources_saves_a_result_another_akun_reads(
    first, second, owner
):
    procurement_id, vendor_id = owner
    oe = confirmed(first, procurement_id, sheet=OE)
    assert evaluations(first, procurement_id) == []
    offer = confirmed(
        first, procurement_id, role="VENDOR_BID", vendor_id=vendor_id, sheet=OFFER
    )
    [result] = evaluations(second, procurement_id)
    assert result["vendor_id"] == vendor_id
    assert result["vendor_name"] == "PT Satu"
    assert (result["status"], result["classified"], result["timpang"]) == (
        "COMPLETE",
        3,
        1,
    )
    assert result["created_by"]["name"] == "Dewi Evaluator"
    frozen = result["snapshot"]
    assert frozen["oe"]["document_id"] == oe["id"]
    assert frozen["offer"]["document_id"] == offer["id"]
    assert frozen["offer"]["revision"] == 2
    assert frozen["oe"]["sha256"] == oe["sha256"]
    classified = [r for r in frozen["rows"] if "classification" in r]
    assert [(r["number"], r["category"], r["classification"]) for r in classified] == [
        ("1.1", "MATERIAL", "TIMPANG"),
        ("1.1", "SERVICE", "TIDAK_TIMPANG"),
        ("1.2", "MATERIAL", "TIDAK_TIMPANG"),
    ]
    assert classified[0]["percentageAgainstOE"] == "1.20"
    assert classified[0]["oeTotal"] == "200"
    activity = first.get("/api/activities").json()["items"][0]
    assert (activity["module"], activity["type"], activity["summary"]) == (
        "PRICE_DEVIATION",
        "EVALUATED",
        "Evaluasi Harga Timpang selesai",
    )
    everything = first.get("/api/price-deviation/evaluations").json()["items"]
    assert [e["id"] for e in everything] == [result["id"]]


def test_the_same_sources_give_no_new_result_and_a_correction_does(first, owner):
    procurement_id, vendor_id = owner
    oe = confirmed(first, procurement_id, sheet=OE)
    offer = confirmed(
        first, procurement_id, role="VENDOR_BID", vendor_id=vendor_id, sheet=OFFER
    )
    assert confirm(first, offer, 2).status_code == 200  # left unchanged
    assert confirm(first, oe, 2).status_code == 200
    [old] = evaluations(first, procurement_id)
    fix = {"row_id": "T:r12", "field": "description", "value": "Urugan pasir"}
    assert confirm(first, offer, 2, [fix]).status_code == 200
    new, kept = evaluations(first, procurement_id)
    assert kept == old  # a result never changes
    assert (new["status"], new["classified"], new["unevaluated"]) == ("PARTIAL", 2, 2)
    reasons = {
        (u["number"], u["side"], u["reason"]) for u in new["snapshot"]["unevaluated"]
    }
    assert reasons == {("1.2", "OE", "ONLY_IN_OE"), ("1.2", "OFFER", "ONLY_IN_OFFER")}


def test_each_vendor_has_its_own_result_from_the_same_oe(first, owner):
    # PD-T11
    procurement_id, vendor_id = owner
    other = first.post(
        f"/api/procurements/{procurement_id}/vendors", json={"name": "PT Dua"}
    ).json()["id"]
    confirmed(
        first, procurement_id, role="VENDOR_BID", vendor_id=vendor_id, sheet=OFFER
    )
    confirmed(first, procurement_id, role="VENDOR_BID", vendor_id=other, sheet=OE)
    assert evaluations(first, procurement_id) == []  # no OE yet
    confirmed(first, procurement_id, sheet=OE)
    by_vendor = {e["vendor_name"]: e for e in evaluations(first, procurement_id)}
    assert {name: e["timpang"] for name, e in by_vendor.items()} == {
        "PT Satu": 1,
        "PT Dua": 0,
    }


def test_a_report_is_noted_and_an_unknown_result_is_not_found(first, owner):
    procurement_id, vendor_id = owner
    confirmed(first, procurement_id, sheet=OE)
    confirmed(
        first, procurement_id, role="VENDOR_BID", vendor_id=vendor_id, sheet=OFFER
    )
    [result] = evaluations(first, procurement_id)
    base = f"/api/procurements/{procurement_id}/price-deviation/evaluations"
    assert first.post(f"{base}/{result['id']}/exports").status_code == 204
    activity = first.get("/api/activities").json()["items"][0]
    assert (activity["type"], activity["summary"]) == (
        "EXPORTED",
        "Laporan Excel dibuat",
    )
    assert first.get(f"{base}/{result['id']}").json()["id"] == result["id"]
    missing = first.get(f"{base}/00000000-0000-0000-0000-000000000000")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "EVALUATION_NOT_FOUND"
