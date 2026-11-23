"""Pengadaan, Vendor, and Aktivitas through the HTTP API against PostgreSQL."""

import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text, update
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.main import create_app
from app.modules.accounts.infrastructure.tables import AccountRow

HTTPS = "https://testserver"

DRAFT = {
    "name": "Pengecatan Tangki Timbun",
    "function_name": "Asset Operation Kalimantan",
    "category": "Jasa",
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


def year_now() -> int:
    return datetime.now(ZoneInfo("Asia/Jakarta")).year


def number_of(response) -> str:
    return response.json()["number"]


def create(client, **changes):
    return client.post("/api/procurements", json={**DRAFT, **changes})


def error_of(response) -> tuple[str, list]:
    error = response.json()["error"]
    return error["code"], error["issues"]


# --- flow -------------------------------------------------------------------


def test_a_procurement_made_by_one_akun_is_seen_and_worked_on_by_another(first, second):
    created = create(first)
    assert created.status_code == 201
    procurement = created.json()
    assert procurement["name"] == DRAFT["name"]
    assert procurement["number"] == f"PRC-{year_now()}-001"
    assert procurement["function_name"] == "Asset Operation Kalimantan"
    assert procurement["category"] == "Jasa"
    assert procurement["revision"] == 1
    assert procurement["vendors"] == []
    uuid.UUID(procurement["id"])

    listed = second.get("/api/procurements").json()["items"]
    assert [p["id"] for p in listed] == [procurement["id"]]

    added = second.post(
        f"/api/procurements/{procurement['id']}/vendors",
        json={"name": "PT Contoh Jaya"},
    )
    assert added.status_code == 201
    vendor = added.json()
    assert vendor["procurement_id"] == procurement["id"]
    assert vendor["name"] == "PT Contoh Jaya"
    assert vendor["procurement_revision"] == 2

    detail = first.get(f"/api/procurements/{procurement['id']}").json()
    assert detail["revision"] == 2
    assert [v["name"] for v in detail["vendors"]] == ["PT Contoh Jaya"]
    assert [
        (a["type"], a["summary"], a["actor"]["name"]) for a in detail["activities"]
    ] == [
        ("VENDOR_ADDED", "Vendor PT Contoh Jaya ditambahkan", "Raka Evaluator"),
        ("CREATED", f"Pengadaan {DRAFT['name']} dibuat", "Dewi Evaluator"),
    ]
    for entry in detail["activities"]:
        assert entry["module"] == "PROCUREMENT"
        assert entry["procurement_id"] == procurement["id"]
        assert entry["snapshot_id"] is None


def test_list_is_newest_first_with_vendors_in_the_order_added(first):
    older = create(first).json()
    newer = create(first, name="Pengadaan Kedua").json()
    for name in ("PT Satu", "PT Dua"):
        first.post(f"/api/procurements/{older['id']}/vendors", json={"name": name})
    items = first.get("/api/procurements").json()["items"]
    assert [p["id"] for p in items] == [newer["id"], older["id"]]
    assert [v["name"] for v in items[1]["vendors"]] == ["PT Satu", "PT Dua"]
    assert items[0]["vendors"] == []


def test_team_activity_lists_every_procurement_newest_first(first, second):
    one = create(first).json()
    two = create(second, name="Pengadaan Kedua").json()
    first.post(f"/api/procurements/{one['id']}/vendors", json={"name": "PT Satu"})
    items = second.get("/api/activities").json()["items"]
    assert [(a["procurement_id"], a["type"], a["actor"]["name"]) for a in items] == [
        (one["id"], "VENDOR_ADDED", "Dewi Evaluator"),
        (two["id"], "CREATED", "Raka Evaluator"),
        (one["id"], "CREATED", "Dewi Evaluator"),
    ]
    assert all(a["created_at"].endswith("+00:00") for a in items)


# --- validation -------------------------------------------------------------


def test_blank_name_is_refused(first):
    response = create(first, name="  ")
    assert response.status_code == 422
    assert error_of(response) == (
        "FIELD_REQUIRED",
        [{"code": "REQUIRED", "field": "name"}],
    )


def test_fungsi_must_be_one_of_the_fixed_fifteen(first):
    response = create(first, function_name="Maintenance")
    assert response.status_code == 422
    assert error_of(response)[0] == "FUNGSI_UNKNOWN"
    # Same match as the page: case and spacing do not matter; the list spelling is kept.
    created = create(first, function_name="  it   KALIMANTAN ").json()
    assert created["function_name"] == "IT Kalimantan"


@pytest.mark.parametrize("category", [None, "", "Lainnya", "barang"])
def test_kategori_must_be_barang_jasa_or_both(first, category):
    response = create(first, category=category)
    assert response.status_code == 422
    assert error_of(response)[0] == "CATEGORY_REQUIRED"


@pytest.mark.parametrize("category", ["Barang", "Jasa", "Barang/Jasa"])
def test_each_kategori_is_accepted(first, category):
    assert create(first, category=category).json()["category"] == category


def test_the_server_numbers_each_pengadaan_in_turn_across_the_team(first, second):
    year = year_now()
    numbers = [number_of(create(client)) for client in (first, second, first)]
    assert numbers == [f"PRC-{year}-001", f"PRC-{year}-002", f"PRC-{year}-003"]


def test_a_number_from_the_page_is_refused(first):
    response = create(first, number="PRC-2026-001")
    assert response.status_code == 422
    assert error_of(response)[0] == "REQUEST_VALIDATION_FAILED"


def insert_number(database, number: str) -> None:
    with database.transaction() as db:
        db.execute(
            text(
                "INSERT INTO procurements (id, name, number, function_name, category,"
                " revision) VALUES (:id, 'Lama', :number, 'Asset Operation Kalimantan',"
                " 'Jasa', 1)"
            ),
            {"id": uuid.uuid4(), "number": number},
        )


def test_numbering_continues_after_the_highest_of_the_year_and_ignores_other_formats(
    first, database
):
    year = year_now()
    for typed in (f"PRC-{year}-007", f"PRC-{year - 1}-120", "UJI-001", f"PRC-{year}-x"):
        insert_number(database, typed)
    assert number_of(create(first)) == f"PRC-{year}-008"


def test_the_running_number_grows_to_four_digits_after_999(first, database):
    insert_number(database, f"PRC-{year_now()}-999")
    assert number_of(create(first)) == f"PRC-{year_now()}-1000"


def test_the_year_follows_wib_not_utc():
    from app.modules.procurement.application.service import numbering_year

    utc = ZoneInfo("UTC")
    assert numbering_year(datetime(2026, 12, 31, 16, 59, tzinfo=utc)) == 2026
    # 31 December 2026, 17:00 UTC is 1 January 2027, 00:00 in WIB.
    assert numbering_year(datetime(2026, 12, 31, 17, 0, tzinfo=utc)) == 2027


def test_name_is_saved_without_surrounding_spaces(first):
    assert create(first, name="  Pengadaan A ").json()["name"] == "Pengadaan A"


def test_unknown_fields_and_an_actor_from_the_page_are_refused(first):
    response = first.post(
        "/api/procurements",
        json={**DRAFT, "actor": {"account_id": str(uuid.uuid4()), "name": "Palsu"}},
    )
    assert response.status_code == 422
    assert error_of(response)[0] == "REQUEST_VALIDATION_FAILED"


def test_vendor_names_are_unique_per_procurement_ignoring_case(first, second):
    one = create(first).json()
    two = create(first).json()
    assert (
        first.post(f"/api/procurements/{one['id']}/vendors", json={"name": "PT Jaya"})
    ).status_code == 201
    duplicate = second.post(
        f"/api/procurements/{one['id']}/vendors", json={"name": "  pt jaya "}
    )
    assert duplicate.status_code == 409
    assert error_of(duplicate)[0] == "DUPLICATE_VENDOR"
    # Another Pengadaan may have a Vendor of the same name.
    assert (
        first.post(f"/api/procurements/{two['id']}/vendors", json={"name": "PT Jaya"})
    ).status_code == 201


def test_blank_vendor_name_is_refused(first):
    procurement = create(first).json()
    response = first.post(
        f"/api/procurements/{procurement['id']}/vendors", json={"name": "   "}
    )
    assert response.status_code == 422
    assert error_of(response) == (
        "FIELD_REQUIRED",
        [{"code": "REQUIRED", "field": "name"}],
    )


def test_unknown_procurement_is_not_found(first):
    missing = uuid.uuid4()
    assert first.get(f"/api/procurements/{missing}").status_code == 404
    response = first.post(f"/api/procurements/{missing}/vendors", json={"name": "PT A"})
    assert response.status_code == 404
    assert error_of(response)[0] == "PROCUREMENT_NOT_FOUND"


def test_refused_commands_record_no_activity(first):
    procurement = create(first).json()
    first.post(f"/api/procurements/{procurement['id']}/vendors", json={"name": "PT A"})
    before = first.get("/api/activities").json()["items"]
    first.post(f"/api/procurements/{procurement['id']}/vendors", json={"name": "pt a"})
    first.post(f"/api/procurements/{procurement['id']}/vendors", json={"name": ""})
    assert first.get("/api/activities").json()["items"] == before


# --- revision ---------------------------------------------------------------


def test_an_older_revision_is_refused_with_a_conflict(first, second):
    procurement = create(first).json()
    path = f"/api/procurements/{procurement['id']}/vendors"
    assert (second.post(path, json={"name": "PT Dua", "expected_revision": 1})).json()[
        "procurement_revision"
    ] == 2

    stale = first.post(path, json={"name": "PT Satu", "expected_revision": 1})
    assert stale.status_code == 409
    assert error_of(stale) == ("STALE_REVISION", [])
    detail = first.get(f"/api/procurements/{procurement['id']}").json()
    assert [v["name"] for v in detail["vendors"]] == ["PT Dua"]
    assert detail["revision"] == 2
    assert len(detail["activities"]) == 2

    fresh = first.post(path, json={"name": "PT Satu", "expected_revision": 2})
    assert fresh.json()["procurement_revision"] == 3


# --- actor ------------------------------------------------------------------


def test_actor_name_is_copied_and_stays_after_rename_and_nonaktif(
    first, second, database
):
    procurement = create(first).json()
    actor_id = first.get("/api/activities").json()["items"][0]["actor"]["account_id"]
    with database.transaction() as db:
        db.execute(
            update(AccountRow)
            .where(AccountRow.id == uuid.UUID(actor_id))
            .values(name="Nama Baru", active=False)
        )
    entry = second.get(f"/api/procurements/{procurement['id']}").json()["activities"][0]
    assert entry["actor"] == {"account_id": actor_id, "name": "Dewi Evaluator"}


def test_commands_without_a_session_are_refused(application):
    with TestClient(application, base_url=HTTPS) as anonymous:
        assert create(anonymous).status_code == 401
        assert anonymous.get("/api/procurements").status_code == 401
        assert anonymous.get("/api/activities").status_code == 401


# --- database ---------------------------------------------------------------


def test_database_refuses_a_fungsi_outside_the_list(database):
    with pytest.raises(IntegrityError), database.transaction() as db:
        db.execute(
            text(
                "INSERT INTO procurements (id, name, number, function_name, category,"
                " revision) VALUES (:id, 'A', 'N-1', 'Maintenance', 'Jasa', 1)"
            ),
            {"id": uuid.uuid4()},
        )


def test_a_malformed_procurement_id_names_the_path_field(first):
    response = first.get("/api/procurements/bukan-uuid")
    assert response.status_code == 422
    assert error_of(response)[1][0]["field"] == "path.procurement_id"
