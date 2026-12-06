"""Bank Data OE through the HTTP API, against PostgreSQL: OE Historis apart from
any Pengadaan, their publication as Referensi Historis, the confirmed OE of a
Pengadaan entering Bank Data OE, and Bantuan Estimasi from both. Every value
here is invented."""

import copy
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from tests.database import downgrade, upgrade
from tests.stored_files import post_workbook
from tests.test_spreadsheet_documents import SHEET, amount, xlsx
from tests.test_spreadsheet_documents import confirm as confirm_oe
from tests.test_spreadsheet_documents import path as document_path
from tests.test_spreadsheet_documents import upload as upload_oe
from tests.test_stored_documents import HTTPS, PROCUREMENT, code

HISTORICAL = "/api/bank/historical-documents"
YEAR = str(datetime.now(ZoneInfo("Asia/Jakarta")).year)


def item(
    number,
    row,
    description,
    unit,
    material,
    services,
    parent: str | None = "H:r10",
    volume: str | None = "1",
):
    return {
        "id": f"H:r{row}",
        "sourceRow": row,
        "parentId": parent,
        "level": 1,
        "number": number,
        "description": description,
        "descriptionCells": [f"B{row}"],
        "kind": "ITEM",
        "scope": "SPLIT",
        "material": amount("BLANK", None, f"G{row}"),
        "services": amount("BLANK", None, f"H{row}"),
        "unit": None
        if unit is None
        else {"state": "VALUE", "value": unit, "cell": f"D{row}"},
        "volume": amount("BLANK", None, f"C{row}")
        if volume is None
        else amount("VALUE", volume, f"C{row}"),
        "unitPrice": {
            "material": amount("BLANK", None, f"E{row}")
            if material is None
            else amount("VALUE", material, f"E{row}"),
            "services": amount("BLANK", None, f"F{row}")
            if services is None
            else amount("VALUE", services, f"F{row}"),
        },
    }


# An invented OE Historis as the browser's OE reader returns it, with its kop.
HISTORICAL_SHEET = {
    "id": "OE",
    "name": "OE",
    "heading": ["OWNER ESTIMATE", "Distribution Reliability & Engineering Kalimantan "],
    "rows": [
        {
            "id": "H:r10",
            "sourceRow": 10,
            "level": 0,
            "number": "I",
            "description": "PEKERJAAN PERSIAPAN",
            "descriptionCells": ["B10"],
            "kind": "CATEGORY",
            "scope": "SPLIT",
            "material": amount("BLANK", None, "G10"),
            "services": amount("BLANK", None, "H10"),
        },
        item("1", 11, "Mobilisasi dan demobilisasi alat", "Ls", None, "8500000"),
        item(
            "2", 12, "Pengecatan tangki timbun", "m²", "40000", "50000", volume="250.50"
        ),
        # Without a Satuan: not a Referensi Historis.
        item("3", 13, "Keterangan pekerjaan", None, None, None),
        item("4", 14, "Galian tanah", " m³ ", "100000", None),
    ],
    "warnings": [],
}


@pytest.fixture
def application(database, tmp_path):
    return create_app(
        Settings(_env_file=None, upload_root=tmp_path / "runtime"),  # pyright: ignore[reportCallIssue]
        database=database,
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


def upload(client, *, marker="historis", sheet=None, filename="OE-Historis-2024.xlsx"):
    return post_workbook(
        client,
        HISTORICAL,
        {
            "filename": filename,
            "sheet": sheet if sheet is not None else HISTORICAL_SHEET,
        },
        content=xlsx(marker),
    )


def metadata(client, document, revision, function_name, period):
    return client.put(
        f"{HISTORICAL}/{document['id']}/metadata",
        json={
            "expected_revision": revision,
            "function_name": function_name,
            "period": period,
        },
    )


def confirm(client, document, revision, acknowledged=True):
    return client.post(
        f"{HISTORICAL}/{document['id']}/confirmation",
        json={"expected_revision": revision, "acknowledged": acknowledged},
    )


def publish(client, document, revision):
    return client.post(
        f"{HISTORICAL}/{document['id']}/publication",
        json={"expected_revision": revision},
    )


def estimate(client, description, unit, quantity="1"):
    response = client.post(
        "/api/bank/estimate",
        json={"description": description, "unit": unit, "quantity": quantity},
    )
    assert response.status_code == 200, response.text
    return response.json()


def latest_activity(client):
    return client.get("/api/activities").json()["items"][0]


@pytest.fixture
def draft(first):
    response = upload(first)
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture
def published(first, draft):
    saved = metadata(
        first, draft, 1, "Distribution Reliability & Engineering Kalimantan", "2024"
    )
    assert saved.status_code == 200, saved.text
    confirmed = confirm(first, draft, 2)
    assert confirmed.status_code == 200, confirmed.text
    done = publish(first, draft, 3)
    assert done.status_code == 200, done.text
    return done.json()


# --- upload ------------------------------------------------------------------


def test_an_oe_historis_is_uploaded_as_a_draft_without_a_pengadaan(
    first, second, draft
):
    assert draft["status"] == "DRAFT"
    assert draft["revision"] == 1
    assert draft["filename"] == "OE-Historis-2024.xlsx"
    # The kop names one Fungsi exactly; the periode is left to the Evaluator.
    assert draft["function_name"] == "Distribution Reliability & Engineering Kalimantan"
    assert draft["period"] is None
    assert draft["uploaded_by"]["name"] == "Dewi Evaluator"
    assert (draft["item_count"], draft["reference_count"]) == (3, 0)
    assert [
        (i["description"], i["unit"], i["material"], i["services"])
        for i in draft["items"]
    ] == [
        ("Mobilisasi dan demobilisasi alat", "Ls", None, "8500000"),
        ("Pengecatan tangki timbun", "m²", "40000", "50000"),
        ("Galian tanah", "m³", "100000", None),
    ]
    assert draft["items"][0]["location"] == "OE · B11"

    # Another Akun sees it, and the original file is kept as uploaded.
    listed = second.get(HISTORICAL).json()["items"]
    assert [d["id"] for d in listed] == [draft["id"]]
    content = second.get(f"{HISTORICAL}/{draft['id']}/content")
    assert content.status_code == 200
    assert content.content == xlsx("historis")

    entry = latest_activity(second)
    assert (entry["module"], entry["type"], entry["summary"]) == (
        "BANK",
        "UPLOADED",
        "OE-Historis-2024.xlsx selesai dibaca",
    )
    assert entry["actor"]["name"] == "Dewi Evaluator"
    assert entry["procurement_id"] is None


def test_the_same_contents_again_are_refused_as_already_in_bank_data_oe(
    first, second, draft
):
    again = upload(second, filename="Salinan.xlsx")
    assert (again.status_code, code(again)) == (409, "ALREADY_IN_BANK")
    assert len(first.get(HISTORICAL).json()["items"]) == 1
    # Other contents are another OE Historis.
    assert upload(second, marker="lain").status_code == 201


def test_a_kop_without_exactly_one_fungsi_leaves_the_fungsi_empty(first):
    sheet = {
        **copy.deepcopy(HISTORICAL_SHEET),
        "heading": ["HSSE Kalimantan", "IT Kalimantan"],
    }
    response = upload(first, sheet=sheet)
    assert response.status_code == 201, response.text
    assert response.json()["function_name"] is None


def test_a_table_of_the_wrong_shape_is_refused(first):
    sheet = copy.deepcopy(HISTORICAL_SHEET)
    sheet["rows"][1]["parentId"] = "missing"
    response = upload(first, sheet=sheet)
    assert (response.status_code, code(response)) == (422, "INVALID_SHEET")
    assert first.get(HISTORICAL).json()["items"] == []


# --- Fungsi, periode, confirmation and publication ---------------------------


def test_publication_is_refused_until_fungsi_and_periode_are_complete(first):
    sheet = {**copy.deepcopy(HISTORICAL_SHEET), "heading": []}
    draft = upload(first, sheet=sheet).json()
    assert confirm(first, draft, 1).status_code == 200
    refused = publish(first, draft, 2)
    assert (refused.status_code, code(refused)) == (422, "METADATA_REQUIRED")
    assert first.get(f"{HISTORICAL}/{draft['id']}").json()["status"] == "CONFIRMED"


@pytest.mark.parametrize(
    ("function_name", "period", "expected"),
    [
        ("Fungsi Lain", "2024", "FUNGSI_UNKNOWN"),
        ("IT Kalimantan", "24", "INVALID_PERIOD"),
        ("IT Kalimantan", "2024-2025", "INVALID_PERIOD"),
    ],
)
def test_fungsi_and_periode_are_checked(first, draft, function_name, period, expected):
    response = metadata(first, draft, 1, function_name, period)
    assert (response.status_code, code(response)) == (422, expected)


def test_a_draft_must_be_confirmed_before_publication(first, draft):
    assert metadata(first, draft, 1, "IT Kalimantan", "2025").status_code == 200
    refused = publish(first, draft, 2)
    assert (refused.status_code, code(refused)) == (422, "CONFIRMATION_REQUIRED")


def test_an_older_revision_is_refused(first, second, draft):
    assert metadata(first, draft, 1, "IT Kalimantan", "2025").status_code == 200
    stale = metadata(second, draft, 1, "HSSE Kalimantan", "2025")
    assert (stale.status_code, code(stale)) == (409, "STALE_REVISION")


def test_source_warnings_need_acknowledging(first):
    sheet = {**copy.deepcopy(HISTORICAL_SHEET), "warnings": ["Rumus tanpa nilai"]}
    draft = upload(first, sheet=sheet).json()
    refused = confirm(first, draft, 1, acknowledged=False)
    assert (refused.status_code, code(refused)) == (422, "WARNING_REQUIRED")
    assert confirm(first, draft, 1).json()["status"] == "CONFIRMED"


def test_publication_makes_one_referensi_historis_per_item_with_a_satuan(
    first, second, published
):
    assert published["status"] == "PUBLISHED"
    assert published["reference_count"] == 3
    assert published["published_by"]["name"] == "Dewi Evaluator"

    found = estimate(second, "pengecatan TANGKI", "m²", "10")
    assert len(found["references"]) == 1
    reference = found["references"][0]
    assert {
        k: reference[k]
        for k in (
            "source",
            "document_name",
            "procurement_id",
            "function_name",
            "period",
            "description",
            "unit",
            "material",
            "services",
            "total",
            "location",
            "volume",
            "group",
        )
    } == {
        "source": "HISTORICAL_OE",
        "document_name": "OE-Historis-2024.xlsx",
        "procurement_id": None,
        "function_name": "Distribution Reliability & Engineering Kalimantan",
        "period": "2024",
        "description": "Pengecatan tangki timbun",
        "unit": "m²",
        "material": "40000",
        "services": "50000",
        "total": "90000",
        "location": "OE · B12",
        # Volume in the reference's own Satuan; the uraian of the Kelompok above it.
        "volume": "250.5",
        "group": "PEKERJAAN PERSIAPAN",
    }
    # An empty price stays empty in the reference.
    mobilisation = estimate(second, "mobilisasi", "Ls")["references"][0]
    assert (mobilisation["material"], mobilisation["services"]) == (None, "8500000")

    summary = second.get("/api/bank/summary").json()
    # The Satuan Standar of `Ls` is `ls`.
    assert summary == {
        "reference_count": 3,
        "units": ["ls", "m²", "m³"],
        "documents": {"draft": 0, "confirmed": 0, "published": 1},
    }
    entry = latest_activity(second)
    assert (entry["module"], entry["type"], entry["summary"]) == (
        "BANK",
        "PUBLISHED",
        "OE-Historis-2024.xlsx dipublikasikan",
    )
    again = publish(first, published, published["revision"])
    assert (again.status_code, code(again)) == (409, "ALREADY_PUBLISHED")


def publish_sheet(client, sheet, marker="lain", filename="OE-2025.xlsx"):
    document = upload(client, marker=marker, sheet=sheet, filename=filename).json()
    metadata(client, document, 1, "IT Kalimantan", "2025")
    confirm(client, document, 2)
    assert publish(client, document, 3).status_code == 200


def ungrouped_sheet():
    sheet = copy.deepcopy(HISTORICAL_SHEET)
    sheet["rows"] = [
        {**sheet["rows"][0], "description": "  "},
        # Under a Kelompok whose uraian is blank, its Volume left empty.
        item("1", 11, "Sewa genset harian", "unit", "100", None, volume=None),
        # Outside any Kelompok.
        item("2", 12, "Sewa genset bulanan", "unit", "200", None, parent=None),
    ]
    return sheet


def test_the_kelompok_induk_is_shown_but_never_matched(first, published):
    # "Persiapan" is only in the Kelompok induk "PEKERJAAN PERSIAPAN".
    assert estimate(first, "persiapan", "m²")["references"] == []
    assert estimate(first, "pekerjaan pengecatan", "m²")["references"] == []
    [reference] = estimate(first, "pengecatan", "m²")["references"]
    assert reference["group"] == "PEKERJAAN PERSIAPAN"


def test_a_reference_without_volume_or_kelompok_induk_has_them_empty(
    first, procurement
):
    publish_sheet(first, ungrouped_sheet())
    oe_sheet = copy.deepcopy(SHEET)
    del oe_sheet["rows"][1]["parentId"]
    oe_sheet["rows"][1].update(
        level=0,
        description="Sewa genset mingguan",
        unit={"state": "VALUE", "value": "unit", "cell": "D11"},
        volume=amount("BLANK", None, "C11"),
    )
    oe = upload_oe(first, procurement["id"], sheet=oe_sheet).json()
    fix = {"row_id": "RAB:r12", "field": "material", "value": "300000"}
    assert confirm_oe(first, oe, 1, [fix]).status_code == 200

    found = estimate(first, "sewa genset", "unit")["references"]
    assert [(r["description"], r["volume"], r["group"]) for r in found] == [
        ("Sewa genset harian", None, None),
        ("Sewa genset bulanan", "1", None),
        ("Sewa genset mingguan", None, None),
    ]


def test_references_published_before_they_kept_volume_and_kelompok_induk_get_them(
    first, published, migrated_database_url
):
    publish_sheet(first, ungrouped_sheet())
    # Back to the schema they were published under, then migrated as a deploy
    # does: both come from each OE Historis as read, without reading it again.
    downgrade(migrated_database_url, "0017")
    upgrade(migrated_database_url)

    [painting] = estimate(first, "pengecatan", "m²")["references"]
    assert (painting["volume"], painting["group"]) == ("250.5", "PEKERJAAN PERSIAPAN")
    found = estimate(first, "sewa genset", "unit")["references"]
    assert [(r["description"], r["volume"], r["group"]) for r in found] == [
        ("Sewa genset harian", None, None),
        ("Sewa genset bulanan", "1", None),
    ]


def test_changing_fungsi_or_periode_takes_the_references_out_until_published_again(
    first, published
):
    changed = metadata(
        first, published, published["revision"], "HSSE Kalimantan", "2023"
    )
    assert changed.status_code == 200, changed.text
    assert (changed.json()["status"], changed.json()["reference_count"]) == ("DRAFT", 0)
    assert estimate(first, "pengecatan", "m²")["references"] == []
    revision = changed.json()["revision"]
    assert confirm(first, published, revision).status_code == 200
    assert publish(first, published, revision + 1).status_code == 200
    reference = estimate(first, "pengecatan", "m²")["references"][0]
    assert (reference["function_name"], reference["period"]) == (
        "HSSE Kalimantan",
        "2023",
    )


# --- Bantuan Estimasi ------------------------------------------------------


def test_bantuan_estimasi_takes_the_middle_value_of_material_and_of_jasa(
    first, published
):
    other = copy.deepcopy(HISTORICAL_SHEET)
    other["rows"][2] = item("2", 12, "Pengecatan ulang tangki", "m²", None, "70000")
    second_doc = upload(
        first, marker="2025", sheet=other, filename="OE-2025.xlsx"
    ).json()
    metadata(first, second_doc, 1, "IT Kalimantan", "2025")
    confirm(first, second_doc, 2)
    assert publish(first, second_doc, 3).status_code == 200

    found = estimate(first, "tangki", "m²", "10")
    assert [r["document_name"] for r in found["references"]] == [
        "OE-2025.xlsx",
        "OE-Historis-2024.xlsx",
    ]
    # Material 0 and 40000; Jasa 70000 and 50000.
    assert found["material_unit_price"] == "20000"
    assert found["services_unit_price"] == "60000"
    assert found["unit_price"] == "80000"
    assert found["material_total"] == "200000"
    assert found["services_total"] == "600000"
    assert found["total"] == "800000"


def test_bantuan_estimasi_uses_every_spelling_of_the_satuan_standar(
    first, published, procurement
):
    other = copy.deepcopy(HISTORICAL_SHEET)
    other["rows"][2] = item("2", 12, "Pengecatan tangki timbun", "M2", "60000", "50000")
    second_doc = upload(
        first, marker="2025", sheet=other, filename="OE-2025.xlsx"
    ).json()
    metadata(first, second_doc, 1, "IT Kalimantan", "2025")
    confirm(first, second_doc, 2)
    assert publish(first, second_doc, 3).status_code == 200

    found = estimate(first, "pengecatan tangki", " m2 ", "2")
    assert found["unit"] == "m²"
    # Each reference keeps the Satuan its document writes.
    assert [(r["document_name"], r["unit"]) for r in found["references"]] == [
        ("OE-2025.xlsx", "M2"),
        ("OE-Historis-2024.xlsx", "m²"),
    ]
    # Material 40000 and 60000; Jasa 50000 twice.
    assert (found["unit_price"], found["total"]) == ("100000", "200000")

    # An OE Pengadaan follows the same rule: its `ls` and the OE Historis `Ls`.
    oe = upload_oe(first, procurement["id"]).json()
    fix = {"row_id": "RAB:r12", "field": "material", "value": "300000"}
    assert confirm_oe(first, oe, 1, [fix]).status_code == 200
    mobilisation = estimate(first, "mobilisasi", "LS")
    assert mobilisation["unit"] == "ls"
    assert [(r["document_name"], r["unit"]) for r in mobilisation["references"]] == [
        ("OE-2025.xlsx", "Ls"),
        ("OE-Historis-2024.xlsx", "Ls"),
        ("OE.xlsx", "ls"),
    ]

    summary = first.get("/api/bank/summary").json()
    assert (summary["reference_count"], summary["units"]) == (7, ["ls", "m²", "m³"])


def test_bantuan_estimasi_without_a_matching_reference_has_no_price(first, published):
    found = estimate(first, "pengecatan", "m")
    assert found == {
        "unit": "m",
        "references": [],
        # External AI is off here: no Acuan Mirip, and no flag.
        "similar_candidates": [],
        "similar_unavailable": False,
        "material_unit_price": None,
        "services_unit_price": None,
        "unit_price": None,
        "material_total": None,
        "services_total": None,
        "total": None,
    }


def test_a_quantity_that_is_not_a_number_is_refused(first):
    response = first.post(
        "/api/bank/estimate",
        json={"description": "tangki", "unit": "m²", "quantity": "1,5"},
    )
    assert (response.status_code, code(response)) == (422, "INVALID_QUANTITY")


# --- OE Pengadaan ------------------------------------------------------------


@pytest.fixture
def procurement(first):
    return first.post("/api/procurements", json=PROCUREMENT).json()


def references_of(client, document_id):
    return [
        r
        for r in estimate(client, "mobilisasi", "ls")["references"]
        if r["document_id"] == document_id
    ]


def test_a_confirmed_oe_pengadaan_enters_bank_data_oe_without_a_draft(
    first, procurement
):
    sheet = copy.deepcopy(SHEET)
    sheet["rows"][1]["volume"] = amount("VALUE", "12.50", "C11")
    oe = upload_oe(first, procurement["id"], sheet=sheet).json()
    # Not confirmed yet: not in Bank Data OE.
    assert references_of(first, oe["id"]) == []
    fix = {"row_id": "RAB:r12", "field": "material", "value": "300000"}
    assert confirm_oe(first, oe, 1, [fix]).status_code == 200

    [reference] = references_of(first, oe["id"])
    assert reference == {
        "id": f"{oe['id']}:1",
        "source": "PROCUREMENT_OE",
        "document_id": oe["id"],
        "document_name": "OE.xlsx",
        "procurement_id": procurement["id"],
        "function_name": "Asset Operation Kalimantan",
        "period": YEAR,
        "description": "Mobilisasi alat",
        "unit": "ls",
        # From the confirmed row and its parent row.
        "volume": "12.5",
        "group": "PEKERJAAN PERSIAPAN",
        "material": "1000000",
        "services": "250000.5",
        "total": "1250000.5",
        "location": "RAB · baris 11",
        "similar": False,
    }
    summary = first.get("/api/bank/summary").json()
    assert (summary["reference_count"], summary["units"]) == (1, ["ls"])
    # Its file is in Bank Data OE: the same contents are "Sudah ada".
    again = post_workbook(
        first, HISTORICAL, {"filename": "OE.xlsx", "sheet": SHEET}, content=xlsx()
    )
    assert (again.status_code, code(again)) == (409, "ALREADY_IN_BANK")


def test_replacing_an_oe_pengadaan_replaces_its_references(first, procurement):
    oe = upload_oe(first, procurement["id"]).json()
    fix = {"row_id": "RAB:r12", "field": "material", "value": "300000"}
    confirm_oe(first, oe, 1, [fix])

    sheet = copy.deepcopy(SHEET)
    sheet["rows"][1]["description"] = "Mobilisasi alat berat"
    sheet["rows"][2]["material"] = amount("VALUE", "1", "G12")
    newer = upload_oe(
        first,
        procurement["id"],
        sheet=sheet,
        content=xlsx("pengganti"),
        replaces={"document_id": oe["id"], "expected_revision": 2},
    )
    assert newer.status_code == 201, newer.text
    newer = newer.json()
    # The replaced OE leaves Bank Data OE at once; the new one enters once confirmed.
    assert references_of(first, oe["id"]) == []
    assert references_of(first, newer["id"]) == []
    assert confirm_oe(first, newer, 1).status_code == 200
    assert [r["description"] for r in references_of(first, newer["id"])] == [
        "Mobilisasi alat berat"
    ]


def test_removing_an_oe_pengadaan_takes_its_references_out(first, procurement):
    oe = upload_oe(first, procurement["id"]).json()
    fix = {"row_id": "RAB:r12", "field": "material", "value": "300000"}
    confirm_oe(first, oe, 1, [fix])
    assert len(references_of(first, oe["id"])) == 1

    removed = first.delete(document_path(oe), params={"expected_revision": 2})
    assert removed.status_code == 200, removed.text
    assert references_of(first, oe["id"]) == []
    assert first.get("/api/bank/summary").json()["reference_count"] == 0
