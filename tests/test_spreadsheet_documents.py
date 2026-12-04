"""OE and Rincian Penawaran kept on the server through the HTTP API, against
PostgreSQL. The browser reads the XLSX; its table arrives with the file and is
kept as the candidate. The review rules are the frontend's (spreadsheet.ts,
owner-estimate.ts, offer-spreadsheet.ts); every value here is invented."""

import copy
import functools
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import Settings
from app.main import create_app
from app.modules.documents.infrastructure.tables import ConfirmedSpreadsheetRow
from tests.linked_workbook import linked_workbook
from tests.stored_files import post_workbook
from tests.test_document_validation import make_xlsx, workbook_parts
from tests.test_spreadsheet_reading import (
    RAB,
    RAB_XLS,
    chart_sheet,
    macro_sheet,
    workbook,
)
from tests.test_stored_documents import HTTPS, PROCUREMENT, blank_pdf, code
from tests.xls_builder import make_xls


def amount(state, value, cell, **extra):
    return {"state": state, "value": value, "cell": cell, **extra}


# An invented OE table as the browser's reader returns it.
SHEET = {
    "id": "RAB",
    "name": "RAB",
    "rows": [
        {
            "id": "RAB:r10",
            "sourceRow": 10,
            "level": 0,
            "number": "I",
            "description": "PEKERJAAN PERSIAPAN",
            "descriptionCells": ["B10"],
            "descriptionUnavailable": False,
            "kind": "CATEGORY",
            "scope": "SPLIT",
            "material": amount("BLANK", None, "G10"),
            "services": amount("BLANK", None, "H10"),
        },
        {
            "id": "RAB:r11",
            "sourceRow": 11,
            "parentId": "RAB:r10",
            "level": 1,
            "number": "1",
            "numberSource": {"cell": "A11", "position": "NO"},
            "description": "Mobilisasi alat",
            "descriptionCells": ["B11"],
            "descriptionUnavailable": False,
            "kind": "ITEM",
            "scope": "SPLIT",
            "material": amount(
                "VALUE",
                "1000000",
                "G11",
                formula="C11*E11",
                format={"decimalPlaces": 0, "zeroAsDash": True},
                appearance={"background": "#ffffff", "bold": False},
            ),
            "services": amount("VALUE", "250000.50", "H11"),
            "unit": {"state": "VALUE", "value": "ls", "cell": "D11"},
            "volume": amount("VALUE", "1", "C11"),
            "unitPrice": {
                "material": amount("VALUE", "1000000", "E11"),
                "services": amount("VALUE", "250000.5", "F11"),
            },
        },
        {
            "id": "RAB:r12",
            "sourceRow": 12,
            "parentId": "RAB:r10",
            "level": 1,
            "number": "2",
            "description": "Pembersihan lokasi",
            "descriptionCells": ["B12"],
            "descriptionUnavailable": False,
            "kind": "ITEM",
            "scope": "SPLIT",
            # A formula without a stored value: not available yet.
            "material": amount("UNAVAILABLE", None, "G12", formula="C12*E12"),
            "services": amount("VALUE", "500000", "H12"),
        },
        {
            "id": "RAB:r13",
            "sourceRow": 13,
            "level": 0,
            "number": "",
            "description": "TOTAL",
            "descriptionCells": ["B13"],
            "descriptionUnavailable": False,
            "kind": "TOTAL",
            "scope": "COMBINED",
            "material": amount("BLANK", None, "G13"),
            "services": amount("VALUE", "1750000.5", "H13"),
            "combined": amount("VALUE", "1750000.5", "H13"),
        },
        {
            "id": "RAB:r14",
            "sourceRow": 14,
            "level": 0,
            "number": "",
            "description": "Dibuat oleh",
            "descriptionCells": ["B14"],
            "descriptionUnavailable": False,
            "kind": "NOTE",
            "scope": "NONE",
            "material": amount("BLANK", None, "G14"),
            "services": amount("BLANK", None, "H14"),
        },
    ],
    "warnings": [],
}
FIX = {"row_id": "RAB:r12", "field": "material", "value": "300000.00"}


@functools.cache
def xlsx(marker: str = "") -> bytes:
    """The same bytes on every call: a ZIP written now carries the current time."""
    parts = workbook_parts()
    if marker:
        parts["docProps/fictional.xml"] = f"<p>{marker}</p>"
    return make_xlsx(parts)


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
def owner(first):
    procurement = first.post("/api/procurements", json=PROCUREMENT).json()
    vendor = first.post(
        f"/api/procurements/{procurement['id']}/vendors", json={"name": "PT Satu"}
    ).json()
    return procurement["id"], vendor["id"]


def upload(client, procurement_id, *, role="OE", sheet=None, content=None, **extra):
    """As the frontend saves it: the workbook stored in parts, then named."""
    body = {
        "role": role,
        "filename": "OE.xlsx" if role == "OE" else "Penawaran.xlsx",
        "sheet": sheet if sheet is not None else SHEET,
        **extra,
    }
    return post_workbook(
        client,
        f"/api/procurements/{procurement_id}/spreadsheets",
        body,
        content=content if content is not None else xlsx(),
    )


def path(document, suffix=""):
    return (
        f"/api/procurements/{document['procurement_id']}"
        f"/documents/{document['id']}{suffix}"
    )


def confirm(client, document, revision, edits=(), acknowledged=True):
    return client.post(
        path(document, "/spreadsheet/confirmation"),
        json={
            "expected_revision": revision,
            "edits": list(edits),
            "acknowledged": acknowledged,
        },
    )


def activities(client):
    return client.get("/api/activities").json()["items"]


def documents(client):
    return client.get("/api/documents").json()["items"]


@pytest.fixture
def oe(first, owner):
    response = upload(first, owner[0])
    assert response.status_code == 201, response.text
    return response.json()


# --- upload ------------------------------------------------------------------


def test_an_uploaded_oe_keeps_its_file_and_table_and_another_akun_sees_it(
    first, second, oe, owner
):
    assert oe["role"] == "OE"
    assert oe["vendor_id"] is None
    assert oe["content_type"] == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert oe["extraction"] is None and oe["review"] is None
    summary = oe["spreadsheet"]
    assert summary["revision"] == 1
    assert summary["status"] == "REVIEW_REQUIRED"
    assert summary["acknowledged"] is False
    assert summary["sheet"] == {"id": "RAB", "name": "RAB", "row_count": 5}
    assert summary["updated_by"]["name"] == "Dewi Evaluator"
    assert summary["confirmed_by"] is None

    assert [d["id"] for d in documents(second)] == [oe["id"]]
    table = second.get(path(oe, "/spreadsheet")).json()
    # The table is kept exactly as the browser read it.
    assert table["candidate"] == SHEET
    assert table["reviewed"] is None
    assert table["edits"] == []

    original = second.get(path(oe, "/content"))
    assert original.status_code == 200
    assert original.content == xlsx()

    latest = activities(second)[0]
    assert (latest["module"], latest["type"]) == ("PRICE_DEVIATION", "UPLOADED")
    assert latest["summary"] == "OE.xlsx selesai dibaca; menunggu pemeriksaan"
    assert latest["actor"]["name"] == "Dewi Evaluator"


def test_a_rincian_penawaran_belongs_to_a_vendor_of_the_pengadaan(first, owner):
    procurement_id, vendor_id = owner
    response = upload(first, procurement_id, role="VENDOR_BID", vendor_id=vendor_id)
    assert response.status_code == 201, response.text
    assert response.json()["vendor_id"] == vendor_id
    assert activities(first)[0]["summary"] == (
        "Penawaran.xlsx selesai dibaca; menunggu pemeriksaan dokumen"
    )

    assert code(upload(first, procurement_id, role="VENDOR_BID")) == (
        "INVALID_DOCUMENT_ROLE"
    )
    other = first.post("/api/procurements", json=PROCUREMENT)
    stranger = first.post(
        f"/api/procurements/{other.json()['id']}/vendors", json={"name": "PT Dua"}
    ).json()
    refused = upload(first, procurement_id, role="VENDOR_BID", vendor_id=stranger["id"])
    assert (refused.status_code, code(refused)) == (404, "VENDOR_NOT_FOUND")
    # An OE has no Vendor.
    assert code(upload(first, procurement_id, vendor_id=vendor_id)) == (
        "INVALID_DOCUMENT_ROLE"
    )


def test_a_newer_rincian_penawaran_replaces_the_vendors_older_one(first, owner):
    procurement_id, vendor_id = owner
    older = upload(first, procurement_id, role="VENDOR_BID", vendor_id=vendor_id)
    newer = upload(
        first,
        procurement_id,
        role="VENDOR_BID",
        vendor_id=vendor_id,
        content=xlsx("baru"),
    )
    assert newer.status_code == 201, newer.text
    listed = {d["id"]: d for d in documents(first)}
    assert listed[older.json()["id"]]["superseded_by"] == newer.json()["id"]
    assert listed[newer.json()["id"]]["superseded_by"] is None
    assert activities(first)[0]["summary"] == (
        "Penawaran.xlsx menggantikan Penawaran.xlsx; menunggu pemeriksaan dokumen"
    )
    # Ganti OE only.
    replaced = upload(
        first,
        procurement_id,
        role="VENDOR_BID",
        vendor_id=vendor_id,
        replaces={"document_id": newer.json()["id"], "expected_revision": 1},
    )
    assert code(replaced) == "INVALID_DOCUMENT_ROLE"


# --- Ganti OE ----------------------------------------------------------------


def test_a_second_oe_needs_ganti_oe_with_the_revision_the_page_saw(
    first, second, oe, owner
):
    procurement_id = owner[0]
    refused = upload(second, procurement_id, content=xlsx("dua"))
    assert (refused.status_code, code(refused)) == (409, "OWNER_ESTIMATE_EXISTS")

    assert confirm(first, oe, 1, [FIX]).status_code == 200
    stale = upload(
        second,
        procurement_id,
        content=xlsx("dua"),
        replaces={"document_id": oe["id"], "expected_revision": 1},
    )
    assert (stale.status_code, code(stale)) == (409, "STALE_REVISION")

    replacement = upload(
        second,
        procurement_id,
        content=xlsx("dua"),
        replaces={"document_id": oe["id"], "expected_revision": 2},
    )
    assert replacement.status_code == 201, replacement.text
    old = first.get(path(oe)).json()
    assert old["superseded_by"] == replacement.json()["id"]
    latest = activities(first)[0]
    assert latest["summary"] == "OE.xlsx menggantikan OE.xlsx; menunggu pemeriksaan"
    assert latest["actor"]["name"] == "Raka Evaluator"

    # The replaced OE stays readable but takes no more commands.
    assert first.get(path(oe, "/content")).status_code == 200
    assert first.get(path(oe, "/spreadsheet")).json()["status"] == "CONFIRMED"
    refused = confirm(first, oe, 2)
    assert (refused.status_code, code(refused)) == (409, "DOCUMENT_REPLACED")
    gone = upload(
        first,
        procurement_id,
        content=xlsx("tiga"),
        replaces={"document_id": oe["id"], "expected_revision": 2},
    )
    assert code(gone) == "STALE_REVISION"


# --- saving and confirming ---------------------------------------------------


def test_confirming_needs_every_unavailable_cell_resolved(first, oe):
    refused = confirm(first, oe, 1)
    assert (refused.status_code, code(refused)) == (422, "OE_UNRESOLVED")
    blank = confirm(first, oe, 1, [{**FIX, "value": None}])
    assert blank.status_code == 200, blank.text


def test_saving_confirms_with_numeric_rows_and_keeps_the_candidate(
    first, second, oe, application
):
    response = confirm(second, oe, 1, [FIX])
    assert response.status_code == 200, response.text
    summary = response.json()["spreadsheet"]
    assert summary["revision"] == 2
    assert summary["status"] == "CONFIRMED"
    assert summary["acknowledged"] is True
    assert summary["confirmed_by"]["name"] == "Raka Evaluator"
    assert summary["updated_by"]["name"] == "Raka Evaluator"

    table = first.get(path(oe, "/spreadsheet")).json()
    assert table["candidate"] == SHEET
    fixed = table["reviewed"]["rows"][2]["material"]
    assert fixed == {
        "state": "VALUE",
        "value": "300000",
        "cell": "G12",
        "formula": "C12*E12",
    }
    assert table["edits"] == [{**FIX, "value": "300000"}]

    with application.state.database.transaction() as db:
        rows = list(
            db.scalars(
                select(ConfirmedSpreadsheetRow)
                .where(ConfirmedSpreadsheetRow.document_id == oe["id"])
                .order_by(ConfirmedSpreadsheetRow.position)
            )
        )
        assert [(r.row_id, r.parent_row_id, r.level, r.kind) for r in rows] == [
            ("RAB:r10", None, 0, "CATEGORY"),
            ("RAB:r11", "RAB:r10", 1, "ITEM"),
            ("RAB:r12", "RAB:r10", 1, "ITEM"),
            ("RAB:r13", None, 0, "TOTAL"),
            ("RAB:r14", None, 0, "NOTE"),
        ]
        item = rows[1]
        assert (item.number, item.unit, item.revision) == ("1", "ls", 2)
        assert item.volume == Decimal("1")
        assert item.unit_price_services == Decimal("250000.5")
        assert item.material == Decimal("1000000")
        assert item.services == Decimal("250000.50")
        assert rows[2].material == Decimal("300000")
        assert rows[3].combined == Decimal("1750000.5")
        assert rows[0].material is None

    latest = activities(first)[0]
    assert (latest["module"], latest["type"]) == ("PRICE_DEVIATION", "CONFIRMED")
    assert latest["summary"] == "OE.xlsx disimpan dan dikonfirmasi"
    assert latest["actor"]["name"] == "Raka Evaluator"


# A table the server's reader checked: a label on a row and a Harga Satuan it
# derived from Jumlah ÷ Volume.
CHECKED = copy.deepcopy(SHEET)
CHECKED["rows"][1]["unitPrice"]["services"] = amount(
    "VALUE", "250000.5", "H11", derived=True
)
CHECKED["rows"][2]["checks"] = [
    {"code": "VOLUME_MISSING", "reason": "Volume tidak terbaca"},
    {"code": "UNIT_MISSING", "reason": "Satuan tidak terbaca"},
]
CHECKED["warnings"] = ["Total akhir tidak sama dengan jumlah Kelompok Pekerjaan."]


def test_the_labels_and_derived_prices_of_a_checked_table_are_kept_when_confirmed(
    first, owner
):
    document = upload(first, owner[0], sheet=CHECKED)
    assert document.status_code == 201, document.text
    document = document.json()
    assert first.get(path(document, "/spreadsheet")).json()["candidate"] == CHECKED

    # A label does not hold up the confirmation; the sheet warning is acknowledged.
    response = confirm(first, document, 1, [FIX], acknowledged=True)
    assert response.status_code == 200, response.text
    reviewed = first.get(path(document, "/spreadsheet")).json()["reviewed"]
    assert reviewed["rows"][2]["checks"] == CHECKED["rows"][2]["checks"]
    assert reviewed["rows"][1]["unitPrice"]["services"]["derived"] is True
    assert reviewed["warnings"] == CHECKED["warnings"]


def test_leaving_a_confirmed_table_unchanged_changes_nothing(first, oe):
    confirmed = confirm(first, oe, 1, [FIX]).json()
    before = activities(first)[0]["id"]
    again = confirm(first, oe, 2)
    assert again.status_code == 200
    assert again.json()["spreadsheet"] == confirmed["spreadsheet"]
    assert activities(first)[0]["id"] == before


def test_a_later_correction_raises_the_revision_and_keeps_earlier_changes(first, oe):
    confirm(first, oe, 1, [FIX])
    response = confirm(
        first,
        oe,
        2,
        [{"row_id": "RAB:r11", "field": "description", "value": "Mobilisasi"}],
    )
    assert response.json()["spreadsheet"]["revision"] == 3
    table = first.get(path(oe, "/spreadsheet")).json()
    rows = table["reviewed"]["rows"]
    assert rows[1]["description"] == "Mobilisasi"
    assert rows[2]["material"]["value"] == "300000"
    assert len(table["edits"]) == 2


def test_an_older_revision_is_refused(first, second, oe):
    assert confirm(first, oe, 1, [FIX]).status_code == 200
    stale = confirm(second, oe, 1, [{**FIX, "value": "1"}])
    assert (stale.status_code, code(stale)) == (409, "STALE_REVISION")
    table = second.get(path(oe, "/spreadsheet")).json()
    assert table["reviewed"]["rows"][2]["material"]["value"] == "300000"


@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        ({"row_id": "RAB:r99", "field": "material", "value": "1"}, "INVALID_CELL"),
        # A note has only its text; a total only its combined Jumlah.
        ({"row_id": "RAB:r14", "field": "material", "value": "1"}, "INVALID_CELL"),
        ({"row_id": "RAB:r13", "field": "material", "value": "1"}, "INVALID_CELL"),
        ({"row_id": "RAB:r11", "field": "material", "value": "-5"}, "INVALID_VALUE"),
        ({"row_id": "RAB:r11", "field": "material", "value": "1,5"}, "INVALID_VALUE"),
        ({"row_id": "RAB:r11", "field": "description", "value": " "}, "INVALID_VALUE"),
        (
            {"row_id": "RAB:r11", "field": "description", "value": "x" * 5001},
            "INVALID_VALUE",
        ),
    ],
)
def test_cells_are_checked_as_the_page_checks_them(first, oe, edit, expected):
    refused = confirm(first, oe, 1, [FIX, edit])
    assert (refused.status_code, code(refused)) == (422, expected)
    assert first.get(path(oe)).json()["spreadsheet"]["revision"] == 1


def test_the_same_cell_twice_in_one_save_is_refused(first, oe):
    assert code(confirm(first, oe, 1, [FIX, FIX])) == "INVALID_CELL"


def test_source_warnings_need_acknowledging(first, owner):
    sheet = {**SHEET, "warnings": ["Workbook memakai tautan eksternal."]}
    document = upload(first, owner[0], sheet=sheet).json()
    assert document["spreadsheet"]["warnings"] == ["Workbook memakai tautan eksternal."]
    refused = confirm(first, document, 1, [FIX], acknowledged=False)
    assert code(refused) == "WARNING_REQUIRED"
    response = confirm(first, document, 1, [FIX], acknowledged=True)
    assert response.json()["spreadsheet"]["acknowledged"] is True


def test_a_rincian_penawaran_is_confirmed_by_the_same_rules(first, owner):
    procurement_id, vendor_id = owner
    bid = upload(first, procurement_id, role="VENDOR_BID", vendor_id=vendor_id).json()
    assert code(confirm(first, bid, 1)) == "SPREADSHEET_UNRESOLVED"
    assert confirm(first, bid, 1, [FIX]).status_code == 200
    assert activities(first)[0]["summary"] == (
        "Spreadsheet Penawaran.xlsx disimpan dan dikonfirmasi"
    )


# --- removing ----------------------------------------------------------------


def test_removing_an_oe_only_marks_it_and_a_new_one_can_follow(
    first, second, oe, owner
):
    stale = second.delete(path(oe), params={"expected_revision": 2})
    assert (stale.status_code, code(stale)) == (409, "STALE_REVISION")

    removed = second.delete(path(oe), params={"expected_revision": 1})
    assert removed.status_code == 200, removed.text
    assert removed.json()["removed_at"] is not None
    assert first.get(path(oe, "/content")).status_code == 200
    assert first.get(path(oe, "/spreadsheet")).json()["candidate"] == SHEET
    latest = activities(first)[0]
    assert (latest["type"], latest["summary"]) == (
        "REMOVED",
        "OE.xlsx dihapus dari pengadaan",
    )
    assert latest["actor"]["name"] == "Raka Evaluator"
    refused = confirm(first, oe, 1, [FIX])
    assert (refused.status_code, code(refused)) == (409, "DOCUMENT_REMOVED")

    again = upload(first, owner[0])
    assert again.status_code == 201, again.text


def test_removing_a_rincian_penawaran_lets_the_vendor_upload_again(first, owner):
    procurement_id, vendor_id = owner
    bid = upload(first, procurement_id, role="VENDOR_BID", vendor_id=vendor_id).json()
    assert first.delete(path(bid), params={"expected_revision": 1}).status_code == 200
    assert activities(first)[0]["summary"] == "Penawaran.xlsx dihapus dari vendor"
    again = upload(first, procurement_id, role="VENDOR_BID", vendor_id=vendor_id)
    assert again.status_code == 201
    listed = {d["id"]: d for d in documents(first)}
    # Removed, not replaced.
    assert listed[bid["id"]]["superseded_by"] is None


# --- refused uploads ---------------------------------------------------------


def nothing_stored(client, tmp_path):
    assert documents(client) == []
    # Stored uploads wait under uploads/ until swept; no document was kept.
    originals = tmp_path / "runtime" / "originals"
    assert not any(
        p
        for p in originals.rglob("*.*")
        if "uploads" not in p.relative_to(originals).parts
    )


@pytest.mark.parametrize(
    ("change", "status", "expected"),
    [
        ({"filename": "OE.csv"}, 415, "UNSUPPORTED_DOCUMENT"),
        ({"filename": "OE.pdf"}, 415, "UNSUPPORTED_DOCUMENT"),
        ({"filename": "../OE.xlsx"}, 422, "INVALID_DOCUMENT_FILENAME"),
        ({"content": blank_pdf()}, 415, "DOCUMENT_TYPE_MISMATCH"),
        ({"content": b"PK\x03\x04broken"}, 422, "DOCUMENT_UNREADABLE"),
        ({"role": "FORM_A5"}, 422, "INVALID_DOCUMENT_ROLE"),
    ],
)
def test_a_file_that_is_not_a_safe_xlsx_is_refused(
    first, owner, tmp_path, change, status, expected
):
    # Stored as an .xlsx: the route checks the name the save gives.
    body = {"role": "OE", "filename": "OE.xlsx", "sheet": SHEET, **change}
    content = body.pop("content", xlsx())
    response = post_workbook(
        first,
        f"/api/procurements/{owner[0]}/spreadsheets",
        body,
        content=content,
        filename="OE.xlsx",
    )
    assert (response.status_code, code(response)) == (status, expected)
    nothing_stored(first, tmp_path)


@pytest.mark.parametrize(
    "filename,content,content_type",
    [
        (
            "OE Bermakro.xlsm",
            workbook(RAB, macro_sheet("Makro1"), chart_sheet("Grafik"), macros=True),
            "application/vnd.ms-excel.sheet.macroEnabled.12",
        ),
        ("OE Lama.xls", make_xls(RAB_XLS), "application/vnd.ms-excel"),
        # Kept as what it is, whatever its name says.
        ("OE Diganti Nama.xlsx", make_xls(RAB_XLS), "application/vnd.ms-excel"),
    ],
)
def test_an_xlsm_or_xls_is_kept_as_it_was_uploaded(
    first, owner, filename, content, content_type
):
    response = upload(first, owner[0], content=content, filename=filename)

    assert response.status_code == 201, response.text
    document = response.json()
    assert (document["original_filename"], document["content_type"]) == (
        filename,
        content_type,
    )
    original = first.get(path(document, "/content"))
    assert original.content == content
    assert original.headers["content-type"] == content_type


FIFTY_MIB = 50 * 1024 * 1024


def test_a_50_mib_workbook_is_kept_as_it_is_and_one_over_is_refused(
    first, owner, tmp_path
):
    big = linked_workbook(xlsx(), FIFTY_MIB)

    response = upload(first, owner[0], content=big)

    assert response.status_code == 201, response.text
    document = response.json()
    assert document["byte_size"] == FIFTY_MIB
    assert first.get(path(document, "/content")).content == big
    over = upload(
        first,
        owner[0],
        role="VENDOR_BID",
        vendor_id=owner[1],
        content=linked_workbook(xlsx(), FIFTY_MIB + 1),
    )
    assert (over.status_code, code(over)) == (413, "DOCUMENT_TOO_LARGE")


def test_a_file_over_the_upload_limit_is_refused(
    database, tmp_path, session_for, owner
):
    small = create_app(
        Settings(
            _env_file=None,  # pyright: ignore[reportCallIssue]
            upload_root=tmp_path / "runtime",
            # The PDF limit does not bound a workbook.
            max_upload_bytes=1,
            max_spreadsheet_bytes=len(xlsx()) - 1,
        ),
        database=database,
    )
    with TestClient(small, base_url=HTTPS) as client:
        session_for(client)
        response = upload(client, owner[0])
        assert (response.status_code, code(response)) == (413, "DOCUMENT_TOO_LARGE")
        nothing_stored(client, tmp_path)


def broken(change):
    sheet = copy.deepcopy(SHEET)
    change(sheet)
    return sheet


def _set(path, value):
    def change(sheet):
        target = sheet
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return change


def _delete(path):
    def change(sheet):
        target = sheet
        for key in path[:-1]:
            target = target[key]
        del target[path[-1]]

    return change


@pytest.mark.parametrize(
    "change",
    [
        _set(["rows"], []),
        _delete(["warnings"]),
        _set(["rows", 1, "material", "value"], None),
        _set(["rows", 0, "material", "value"], "5"),
        _set(["rows", 1, "material", "value"], "-1"),
        _set(["rows", 1, "material", "value"], "1e5"),
        _set(["rows", 1, "material", "cell"], "g11"),
        _set(["rows", 1, "kind"], "ROW"),
        _set(["rows", 1, "level"], "1"),
        _set(["rows", 1, "extra"], True),
        _set(["rows", 1, "parentId"], "RAB:r12"),
        _set(["rows", 2, "id"], "RAB:r11"),
        _set(["rows", 2, "sourceRow"], 11),
        _delete(["rows", 3, "combined"]),
        _set(["rows", 1, "material", "appearance"], {"background": "red"}),
        _set(["rows", 1, "checks"], [{"code": "VOLUME_MISSING"}]),
        _set(["rows", 1, "checks"], [{"code": "x", "reason": "Volume tidak terbaca"}]),
        _set(["rows", 1, "checks"], [{"code": "A", "reason": "", "extra": 1}]),
        _set(["rows", 1, "checks"], "Volume tidak terbaca"),
        _set(["rows", 1, "material", "derived"], "yes"),
    ],
)
def test_a_table_of_the_wrong_shape_is_refused(first, owner, tmp_path, change):
    response = upload(first, owner[0], sheet=broken(change))
    assert (response.status_code, code(response)) == (422, "INVALID_SHEET")
    nothing_stored(first, tmp_path)


def test_a_table_of_thousands_of_rows_is_kept_and_too_many_are_refused(
    first, owner, tmp_path
):
    def rows(count):
        return [
            {
                **SHEET["rows"][1],
                "id": f"RAB:r{n}",
                "sourceRow": n,
                "parentId": None,
            }
            for n in range(1, count + 1)
        ]

    refused = upload(first, owner[0], sheet={**SHEET, "rows": rows(20_001)})
    assert code(refused) == "INVALID_SHEET"
    nothing_stored(first, tmp_path)

    kept = upload(first, owner[0], sheet={**SHEET, "rows": rows(5000)})
    assert kept.status_code == 201, kept.text
    assert kept.json()["spreadsheet"]["sheet"]["row_count"] == 5000
