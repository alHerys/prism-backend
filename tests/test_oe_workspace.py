"""OE Workspace through the HTTP API, against PostgreSQL: one Draft OE per
Pengadaan kept on the server, Selesaikan OE installing the OE Pengadaan in
one transaction, the OE status on the Pengadaan, and the OE upload closed
while a Draft is open. Every value here is invented."""

import copy
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from app.core.config import Settings
from app.main import create_app
from app.modules.bank_data_oe.infrastructure.tables import OEWorkspaceDraftRow
from tests.stored_files import post_workbook
from tests.test_bank_data_oe import estimate, item
from tests.test_spreadsheet_documents import amount, xlsx
from tests.test_spreadsheet_documents import confirm as confirm_oe
from tests.test_spreadsheet_documents import path as document_path
from tests.test_spreadsheet_documents import upload as upload_oe
from tests.test_stored_documents import HTTPS, PROCUREMENT, code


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


@pytest.fixture
def procurement(first):
    return first.post("/api/procurements", json=PROCUREMENT).json()


def workspace_path(procurement_id, suffix=""):
    return f"/api/bank/workspaces/{procurement_id}{suffix}"


def group(node_id, description, *children):
    return {
        "id": node_id,
        "kind": "group",
        "description": description,
        "children": list(children),
    }


def work(node_id, description, quantity, unit, typed=None, similar_accepted=None):
    """An Item; `similar_accepted` None leaves the flag out, as the page does
    for an Item without Pakai acuan mirip."""
    node = {
        "id": node_id,
        "kind": "item",
        "description": description,
        "quantity": quantity,
        "unit": unit,
        "children": [],
    }
    if typed is not None:
        node["typed"] = typed
    if similar_accepted is not None:
        node["similar_accepted"] = similar_accepted
    return node


# As kept: every Item carries Pakai acuan mirip, here not used.
TREE = [
    group(
        "g1",
        "Pekerjaan persiapan",
        work("i1", "Mobilisasi alat", "1", "Ls", similar_accepted=False),
        group(
            "g2",
            "Pengecatan",
            work(
                "i2",
                "Pengecatan dinding pos jaga",
                "12",
                "m²",
                {
                    "material": "20000",
                    "service": "40000",
                },
                similar_accepted=False,
            ),
        ),
    )
]
PRICES = {
    "i1": {"material": "0", "service": "8500000"},
    "i2": {"material": "20000", "service": "40000"},
}

# The table the browser reads from the XLSX the page writes from TREE.
WRITTEN_SHEET = {
    "id": "OE",
    "name": "OE",
    "rows": [
        {
            "id": "OE:r10",
            "sourceRow": 10,
            "level": 0,
            "number": "I",
            "description": "Pekerjaan persiapan",
            "descriptionCells": ["B10"],
            "kind": "CATEGORY",
            "scope": "SPLIT",
            "material": amount("BLANK", None, "G10"),
            "services": amount("BLANK", None, "H10"),
        },
        item("1", 11, "Mobilisasi alat", "Ls", None, "8500000", parent="OE:r10"),
        item(
            "2.1",
            12,
            "Pengecatan dinding pos jaga",
            "m²",
            "20000",
            "40000",
            parent="OE:r10",
        ),
    ],
    "warnings": [],
}
for row in WRITTEN_SHEET["rows"][1:]:
    row["id"] = row["id"].replace("H:", "OE:")


def save(client, procurement_id, tree, revision=None):
    return client.put(
        workspace_path(procurement_id),
        json={"expected_revision": revision, "tree": tree},
    )


def discard(client, procurement_id, revision):
    return client.delete(
        workspace_path(procurement_id), params={"expected_revision": revision}
    )


def finish(
    client, procurement_id, revision, *, tree=None, prices=None, sheet=None, marker=""
):
    return post_workbook(
        client,
        workspace_path(procurement_id, "/completion"),
        {
            "expected_revision": revision,
            "tree": TREE if tree is None else tree,
            "prices": PRICES if prices is None else prices,
            "filename": "OE-PRC-2026-001.xlsx",
            "sheet": WRITTEN_SHEET if sheet is None else sheet,
        },
        content=xlsx(f"workspace{marker}"),
    )


def status_of(client, procurement_id):
    listed = {
        p["id"]: p["oe_status"] for p in client.get("/api/procurements").json()["items"]
    }
    detail = client.get(f"/api/procurements/{procurement_id}").json()["oe_status"]
    assert listed[procurement_id] == detail
    return detail


def current_oes(client, procurement_id):
    return [
        d
        for d in client.get("/api/documents").json()["items"]
        if d["procurement_id"] == procurement_id
        and d["role"] == "OE"
        and d["superseded_by"] is None
        and d["removed_at"] is None
    ]


def latest_activity(client):
    return client.get("/api/activities").json()["items"][0]


@pytest.fixture
def drafted(first, procurement):
    response = save(first, procurement["id"], TREE)
    assert response.status_code == 200, response.text
    return response.json()


# --- Draft --------------------------------------------------------------------


def test_an_empty_tree_without_a_draft_keeps_nothing(first, procurement):
    response = save(first, procurement["id"], [])
    assert response.status_code == 200, response.text
    assert response.json() == {
        "procurement_id": procurement["id"],
        "oe_status": "none",
        "draft": None,
    }
    assert procurement["oe_status"] == "none"
    assert status_of(first, procurement["id"]) == "none"
    assert first.get(workspace_path(procurement["id"])).json()["draft"] is None


def test_the_first_work_saved_starts_a_draft_seen_from_another_account(
    first, second, procurement, drafted
):
    assert drafted["oe_status"] == "draft"
    draft = drafted["draft"]
    assert (draft["status"], draft["revision"], draft["tree"]) == ("DRAFT", 1, TREE)
    assert draft["created_by"]["name"] == "Dewi Evaluator"
    assert (draft["document_id"], draft["prices"], draft["finished_at"]) == (
        None,
        None,
        None,
    )

    seen = second.get(workspace_path(procurement["id"])).json()
    assert seen == drafted
    assert status_of(second, procurement["id"]) == "draft"

    # Another account goes on with it from the revision it saw.
    tree = copy.deepcopy(TREE)
    tree[0]["children"][0]["quantity"] = "2.50"
    saved = save(second, procurement["id"], tree, revision=1)
    assert saved.status_code == 200, saved.text
    draft = saved.json()["draft"]
    assert draft["revision"] == 2
    # Decimals are kept as the page writes them.
    assert draft["tree"][0]["children"][0]["quantity"] == "2.5"
    assert draft["updated_by"]["name"] == "Raka Evaluator"
    assert draft["created_by"]["name"] == "Dewi Evaluator"


def test_saving_the_same_tree_again_changes_nothing(first, procurement, drafted):
    again = save(first, procurement["id"], TREE, revision=1)
    assert again.json()["draft"]["revision"] == 1


def test_an_emptied_draft_stays_a_draft(first, procurement, drafted):
    emptied = save(first, procurement["id"], [], revision=1)
    assert emptied.json()["oe_status"] == "draft"
    assert emptied.json()["draft"]["tree"] == []


def test_colliding_saves_are_refused_as_a_revision_conflict(
    first, second, procurement, drafted
):
    assert save(second, procurement["id"], [], revision=1).status_code == 200
    stale = save(first, procurement["id"], TREE, revision=1)
    assert (stale.status_code, code(stale)) == (409, "STALE_REVISION")
    # A page that saw no Draft cannot overwrite one.
    blind = save(first, procurement["id"], TREE)
    assert (blind.status_code, code(blind)) == (409, "STALE_REVISION")
    assert second.get(workspace_path(procurement["id"])).json()["draft"]["tree"] == []


@pytest.mark.parametrize(
    ("tree", "expected"),
    [
        ([work("i1", "Mobilisasi", "1", "Ls")], "INVALID_TREE"),
        ([group("g1", "A", group("g1", "B"))], "INVALID_TREE"),
        ([group("g1", " ")], "INVALID_TREE"),
        ([group("g1", "A", work("i1", "Mobilisasi", "1", " "))], "INVALID_TREE"),
        ([group("g1", "A", work("i1", "Mobilisasi", "-1", "Ls"))], "INVALID_VALUE"),
        ([group("g1", "A", work("i1", "Mobilisasi", "satu", "Ls"))], "INVALID_VALUE"),
        (
            [
                group(
                    "g1",
                    "A",
                    work("i1", "M", "1", "Ls", {"material": "x", "service": "1"}),
                )
            ],
            "INVALID_VALUE",
        ),
        ([{**group("g1", "A"), "number": "I"}], "INVALID_TREE"),
        (
            [group("g1", "A", work("i1", "M", "1", "Ls", similar_accepted="true"))],
            "INVALID_TREE",
        ),
        (
            [group("g1", "A", work("i1", "M", "1", "Ls", similar_accepted=1))],
            "INVALID_TREE",
        ),
        ([{**group("g1", "A"), "similar_accepted": False}], "INVALID_TREE"),
    ],
)
def test_a_tree_against_the_rules_is_refused(first, procurement, tree, expected):
    response = save(first, procurement["id"], tree)
    assert (response.status_code, code(response)) == (422, expected)
    assert status_of(first, procurement["id"]) == "none"


def test_an_unknown_pengadaan_is_not_found(first):
    response = save(first, str(uuid.uuid4()), TREE)
    assert response.status_code == 404


def test_deleting_the_draft_leaves_belum_ada_and_is_recorded(
    first, second, procurement, drafted
):
    stale = discard(second, procurement["id"], 7)
    assert (stale.status_code, code(stale)) == (409, "STALE_REVISION")

    deleted = discard(second, procurement["id"], 1)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {
        "procurement_id": procurement["id"],
        "oe_status": "none",
        "draft": None,
    }
    assert status_of(first, procurement["id"]) == "none"
    entry = latest_activity(first)
    assert (entry["module"], entry["type"], entry["summary"]) == (
        "BANK",
        "REMOVED",
        "Draft OE Pengecatan Tangki Timbun dihapus",
    )
    assert entry["actor"]["name"] == "Raka Evaluator"
    assert entry["procurement_id"] == procurement["id"]

    again = discard(first, procurement["id"], 1)
    assert again.status_code == 404
    # The page that still shows the deleted Draft gets a conflict.
    stale = save(first, procurement["id"], TREE, revision=1)
    assert (stale.status_code, code(stale)) == (409, "STALE_REVISION")
    # A new Draft starts from nothing.
    fresh = save(first, procurement["id"], TREE)
    assert fresh.json()["draft"]["revision"] == 1


# --- Pakai acuan mirip ----------------------------------------------------------


def piping(valve_accepted=None, pipe_accepted=None, valve="Katup gerbang 6 inci"):
    return [
        group(
            "g1",
            "Perpipaan",
            work("i1", valve, "2", "bh", similar_accepted=valve_accepted),
            work("i2", "Pipa 4 inch", "10", "m", similar_accepted=pipe_accepted),
        )
    ]


def test_pakai_acuan_mirip_of_an_item_is_kept_and_read_again(
    first, second, procurement
):
    saved = save(first, procurement["id"], piping(valve_accepted=True))
    assert saved.status_code == 200, saved.text
    # Every Item carries the flag; one sent without it has not used it.
    kept = piping(valve_accepted=True, pipe_accepted=False)
    assert saved.json()["draft"]["tree"] == kept
    assert second.get(workspace_path(procurement["id"])).json()["draft"]["tree"] == kept


def test_a_draft_saved_before_the_flag_reads_it_as_not_used(
    first, procurement, database
):
    save(first, procurement["id"], piping())
    # The tree as kept before Items carried the flag.
    with database.transaction() as db:
        db.execute(
            update(OEWorkspaceDraftRow)
            .where(OEWorkspaceDraftRow.procurement_id == uuid.UUID(procurement["id"]))
            .values(tree=piping())
        )
    kept = piping(valve_accepted=False, pipe_accepted=False)
    found = first.get(workspace_path(procurement["id"])).json()["draft"]
    assert found["tree"] == kept
    # Saved back as the page read it, nothing changed.
    again = save(first, procurement["id"], kept, revision=1)
    assert again.json()["draft"]["revision"] == 1


def test_pakai_acuan_mirip_undone_when_the_uraian_changes_stays_undone(
    first, procurement
):
    """The page turns the flag off when the uraian or Satuan Standar changes
    and sends the Item without it."""
    save(first, procurement["id"], piping(valve_accepted=True))
    changed = save(
        first, procurement["id"], piping(valve="Gate valve 6 inci"), revision=1
    )
    kept = piping(valve_accepted=False, pipe_accepted=False, valve="Gate valve 6 inci")
    assert changed.json()["draft"]["tree"] == kept
    assert first.get(workspace_path(procurement["id"])).json()["draft"]["tree"] == kept


def test_pakai_acuan_mirip_pressed_again_for_a_new_uraian_is_kept(first, procurement):
    """Pressed and saved, the uraian changed, and pressed again for the new
    uraian before Simpan draft: kept as the page sends it."""
    save(first, procurement["id"], piping(valve_accepted=True))
    saved = save(
        first,
        procurement["id"],
        piping(valve_accepted=True, valve="Gate valve 6 inci"),
        revision=1,
    )
    kept = piping(valve_accepted=True, pipe_accepted=False, valve="Gate valve 6 inci")
    assert saved.json()["draft"]["tree"] == kept
    assert first.get(workspace_path(procurement["id"])).json()["draft"]["tree"] == kept


def painting_wall():
    """TREE with Pakai acuan mirip on the painting Item."""
    tree = copy.deepcopy(TREE)
    tree[0]["children"][1]["children"][0]["similar_accepted"] = True
    return tree


# --- OE uploaded and OE closed while Draft ------------------------------------


def test_a_draft_is_refused_while_the_pengadaan_has_an_uploaded_oe(first, procurement):
    assert upload_oe(first, procurement["id"]).status_code == 201
    assert status_of(first, procurement["id"]) == "uploaded"
    refused = save(first, procurement["id"], TREE)
    assert (refused.status_code, code(refused)) == (409, "OE_UPLOADED")
    assert first.get(workspace_path(procurement["id"])).json() == {
        "procurement_id": procurement["id"],
        "oe_status": "uploaded",
        "draft": None,
    }


def test_an_oe_upload_is_refused_while_a_draft_is_open(first, procurement, drafted):
    refused = upload_oe(first, procurement["id"])
    assert (refused.status_code, code(refused)) == (409, "OE_WORKSPACE_DRAFT")
    assert current_oes(first, procurement["id"]) == []
    # A Rincian Penawaran is not an OE: it stays open.
    vendor = first.post(
        f"/api/procurements/{procurement['id']}/vendors", json={"name": "PT Contoh"}
    ).json()
    offer = upload_oe(
        first, procurement["id"], role="VENDOR_BID", vendor_id=vendor["id"]
    )
    assert offer.status_code == 201, offer.text

    discard(first, procurement["id"], 1)
    assert upload_oe(first, procurement["id"]).status_code == 201


def test_an_oe_from_the_drive_folder_is_refused_while_a_draft_is_open(
    first, procurement, drafted
):
    """Saving an OE taken from a Folder Pengadaan goes through the same upload,
    so it is refused before the kept file is even looked up."""
    body = {
        "role": "OE",
        "filename": "OE.xlsx",
        "drive_file": {"id": str(uuid.uuid4()), "sha256": "a" * 64},
        "sheet": WRITTEN_SHEET,
    }
    path = f"/api/procurements/{procurement['id']}/spreadsheets"
    refused = first.post(path, json=body)
    assert (refused.status_code, code(refused)) == (409, "OE_WORKSPACE_DRAFT")

    discard(first, procurement["id"], 1)
    # Without the Draft the same request reaches the Drive file lookup.
    after = first.post(path, json=body)
    assert code(after) != "OE_WORKSPACE_DRAFT"


# --- Selesaikan OE ------------------------------------------------------------


def test_selesaikan_oe_installs_the_confirmed_oe_pengadaan_in_bank_data_oe(
    first, second, procurement, drafted
):
    finished = finish(first, procurement["id"], 1)
    assert finished.status_code == 200, finished.text
    body = finished.json()
    assert body["oe_status"] == "done"
    draft = body["draft"]
    assert draft["status"] == "DONE"
    assert draft["prices"] == PRICES
    assert draft["tree"] == TREE
    assert draft["finished_by"]["name"] == "Dewi Evaluator"

    [oe] = current_oes(second, procurement["id"])
    assert oe["id"] == draft["document_id"]
    assert oe["original_filename"] == "OE-PRC-2026-001.xlsx"
    assert oe["spreadsheet"]["status"] == "CONFIRMED"
    assert status_of(second, procurement["id"]) == "done"
    # Its Item Pekerjaan are Referensi Historis at once.
    found = estimate(second, "dinding pos jaga", "m²")
    assert [(r["document_id"], r["source"]) for r in found["references"]] == [
        (oe["id"], "PROCUREMENT_OE")
    ]
    assert found["unit_price"] == "60000"

    entry = latest_activity(second)
    assert (entry["module"], entry["type"], entry["summary"]) == (
        "BANK",
        "COMPLETED",
        "OE OE-PRC-2026-001.xlsx diselesaikan di OE Workspace",
    )
    assert entry["actor"]["name"] == "Dewi Evaluator"

    # Selesai is read only.
    revision = draft["revision"]
    for refused in (
        save(second, procurement["id"], [], revision=revision),
        discard(second, procurement["id"], revision),
        finish(second, procurement["id"], revision, marker="lagi"),
    ):
        assert (refused.status_code, code(refused)) == (409, "OE_DONE")
    # The OE Pengadaan it became may still be replaced: Selesai stays until then.
    assert second.get(workspace_path(procurement["id"])).json() == body


def test_selesaikan_oe_keeps_pakai_acuan_mirip_and_the_harga_as_sent(
    first, procurement
):
    tree = painting_wall()
    save(first, procurement["id"], tree)
    finished = finish(first, procurement["id"], 1, tree=tree)
    assert finished.status_code == 200, finished.text
    draft = finished.json()["draft"]
    assert draft["prices"] == PRICES
    assert draft["tree"] == tree
    assert first.get(workspace_path(procurement["id"])).json()["draft"] == draft


def test_selesaikan_oe_saves_the_tree_first_even_without_an_earlier_draft(
    first, procurement
):
    finished = finish(first, procurement["id"], None)
    assert finished.status_code == 200, finished.text
    assert finished.json()["oe_status"] == "done"


def assert_nothing_changed(client, procurement, revision=1):
    found = client.get(workspace_path(procurement["id"])).json()
    assert found["oe_status"] == "draft"
    assert (found["draft"]["status"], found["draft"]["revision"]) == ("DRAFT", revision)
    assert current_oes(client, procurement["id"]) == []
    assert estimate(client, "dinding pos jaga", "m²")["references"] == []
    assert latest_activity(client)["type"] != "COMPLETED"


@pytest.mark.parametrize(
    ("prices", "expected"),
    [
        ({"i1": PRICES["i1"]}, "OE_UNPRICED"),
        ({**PRICES, "i2": {"material": "1", "service": "satu"}}, "INVALID_VALUE"),
    ],
    ids=["an item without harga", "a harga that is not a number"],
)
def test_selesaikan_oe_is_refused_while_an_item_has_no_harga(
    first, procurement, drafted, prices, expected
):
    refused = finish(first, procurement["id"], 1, prices=prices)
    assert (refused.status_code, code(refused)) == (422, expected)
    assert_nothing_changed(first, procurement)


def test_selesaikan_oe_without_any_item_is_refused(first, procurement):
    tree = [group("g1", "Kosong")]
    save(first, procurement["id"], tree)
    refused = finish(first, procurement["id"], 1, tree=tree, prices={})
    assert (refused.status_code, code(refused)) == (422, "OE_UNPRICED")


def test_a_failed_step_of_selesaikan_oe_leaves_nothing_changed(
    first, procurement, drafted
):
    # The written file reads with a warning: not acknowledged for the Evaluator.
    warned = copy.deepcopy(WRITTEN_SHEET)
    warned["warnings"] = ["Rumus tidak terbaca."]
    changed = copy.deepcopy(TREE)
    changed[0]["description"] = "Pekerjaan awal"
    refused = finish(first, procurement["id"], 1, tree=changed, sheet=warned)
    assert (refused.status_code, code(refused)) == (422, "WARNING_REQUIRED")
    assert_nothing_changed(first, procurement)
    # Not even the tree was kept.
    tree = first.get(workspace_path(procurement["id"])).json()["draft"]["tree"]
    assert tree == TREE

    # A cell the written file left unread.
    unread = copy.deepcopy(WRITTEN_SHEET)
    unread["rows"][1]["services"] = amount("UNAVAILABLE", None, "H11")
    refused = finish(first, procurement["id"], 1, sheet=unread)
    assert (refused.status_code, code(refused)) == (422, "OE_UNRESOLVED")
    assert_nothing_changed(first, procurement)


def test_selesaikan_oe_with_an_older_revision_is_refused(
    first, second, procurement, drafted
):
    save(second, procurement["id"], TREE + [group("g9", "Tambahan")], revision=1)
    refused = finish(first, procurement["id"], 1)
    assert (refused.status_code, code(refused)) == (409, "STALE_REVISION")
    assert_nothing_changed(first, procurement, revision=2)


def test_selesaikan_oe_is_refused_once_an_oe_was_uploaded(first, procurement):
    assert upload_oe(first, procurement["id"]).status_code == 201
    refused = finish(first, procurement["id"], None)
    assert (refused.status_code, code(refused)) == (409, "OE_UPLOADED")


# --- after Selesai --------------------------------------------------------------


@pytest.fixture
def done(first, procurement, drafted):
    response = finish(first, procurement["id"], 1)
    assert response.status_code == 200, response.text
    return response.json()


def test_replacing_the_finished_oe_by_an_upload_makes_it_diunggah(
    first, procurement, done
):
    oe_id = done["draft"]["document_id"]
    newer = upload_oe(
        first,
        procurement["id"],
        content=xlsx("pengganti"),
        replaces={"document_id": oe_id, "expected_revision": 2},
    )
    assert newer.status_code == 201, newer.text
    assert status_of(first, procurement["id"]) == "uploaded"
    assert first.get(workspace_path(procurement["id"])).json()["draft"] is None
    refused = save(first, procurement["id"], TREE)
    assert (refused.status_code, code(refused)) == (409, "OE_UPLOADED")


def test_removing_the_finished_oe_leaves_belum_ada_and_a_new_draft_may_start(
    first, procurement, done
):
    oe = {"id": done["draft"]["document_id"], "procurement_id": procurement["id"]}
    removed = first.delete(document_path(oe), params={"expected_revision": 2})
    assert removed.status_code == 200, removed.text
    assert status_of(first, procurement["id"]) == "none"
    assert first.get(workspace_path(procurement["id"])).json()["draft"] is None
    assert estimate(first, "dinding pos jaga", "m²")["references"] == []

    fresh = save(first, procurement["id"], TREE)
    assert fresh.status_code == 200, fresh.text
    draft = fresh.json()["draft"]
    assert (fresh.json()["oe_status"], draft["status"]) == ("draft", "DRAFT")
    assert (draft["document_id"], draft["prices"]) == (None, None)
    # The upload is closed again while this Draft is open.
    refused = upload_oe(first, procurement["id"])
    assert (refused.status_code, code(refused)) == (409, "OE_WORKSPACE_DRAFT")


def test_the_oe_status_of_each_pengadaan_is_in_the_list(first, procurement, done):
    other = first.post("/api/procurements", json={**PROCUREMENT, "name": "Lain"}).json()
    listed = {
        p["id"]: p["oe_status"] for p in first.get("/api/procurements").json()["items"]
    }
    assert listed == {procurement["id"]: "done", other["id"]: "none"}


def test_an_uploaded_oe_still_needs_its_own_confirmation(first, procurement):
    """The OE status follows the current OE file, confirmed or not."""
    oe = upload_oe(first, procurement["id"]).json()
    assert status_of(first, procurement["id"]) == "uploaded"
    fix = {"row_id": "RAB:r12", "field": "material", "value": "300000"}
    assert confirm_oe(first, oe, 1, [fix]).status_code == 200
    assert status_of(first, procurement["id"]) == "uploaded"
