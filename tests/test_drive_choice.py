# ruff: noqa: F811  (the fixtures imported from test_drive)
"""Folder Pengadaan: the folder is listed first, the Evaluator chooses the
files, and only those are downloaded and read (data-contracts §19.1). An
in-memory Drive and a fake Form A5 reader; nothing leaves the machine."""

import time

from app.modules.drive.contracts import PDF_MIME, XLSX_MIME
from tests.test_drive import (  # noqa: F401  (fixtures)
    LINK,
    a5,
    application,
    book,
    drive,
    finder,
    first,
    new_procurement,
    procurement,
    reader,
    second,
    standard_folder,
    take,
)


def path(procurement_id, check_id=None):
    base = f"/api/procurements/{procurement_id}/drive/checks"
    return base if check_id is None else f"{base}/{check_id}"


def settle(client, procurement_id, answer):
    """The answer once the check no longer runs."""
    for _ in range(1000):
        if answer["status"] != "RUNNING":
            return answer
        time.sleep(0.01)
        answer = client.get(path(procurement_id, answer["check_id"])).json()
    raise AssertionError("check did not settle")


def listed(client, procurement_id, since=None):
    response = client.post(
        path(procurement_id), json={"link": LINK, "since_take_id": since}
    )
    assert response.status_code == 202, response.text
    return settle(client, procurement_id, response.json())


def read(client, procurement_id, check_id, file_ids):
    response = client.post(
        path(procurement_id, check_id) + "/read", json={"file_ids": file_ids}
    )
    assert response.status_code == 202, response.text
    return settle(client, procurement_id, response.json())


def chosen(answer):
    return [item["id"] for item in answer["items"] if item["chosen"]]


def items(answer):
    return {
        item["name"]: {k: v for k, v in item.items() if k not in ("id", "name")}
        for item in answer["items"]
    }


def test_a_check_only_lists_the_folder_until_files_are_chosen(
    first, procurement, drive, reader
):
    standard_folder(drive, reader)
    drive.folder("sub", "Arsip Revisi", parent="folder-a")
    drive.file("folder-a", "f-photo", "Foto Lokasi.jpg", "image/jpeg", b"jpg")

    answer = listed(first, procurement)

    assert answer["status"] == "LISTED"
    assert answer["folder"]["name"] == "Perbaikan Dermaga Fiktif"
    assert answer["used_by"] == []
    assert items(answer) == {
        "OE-Perbaikan-Dermaga.xlsx": {
            "format": "XLSX",
            "readable": True,
            "chosen": True,
        },
        "Form-A5-Karang.pdf": {"format": "PDF", "readable": True, "chosen": True},
        "Penawaran-Karang-Bahari-Fiktif.xlsx": {
            "format": "XLSX",
            "readable": True,
            "chosen": True,
        },
        "Arsip Revisi": {"format": "FOLDER", "readable": False, "chosen": False},
        "Foto Lokasi.jpg": {"format": "OTHER", "readable": False, "chosen": False},
    }
    assert [call for call in drive.calls if call[0] == "download"] == []


def downloads(drive):
    return sorted(item for call, item in drive.calls if call == "download")


def test_only_the_chosen_files_are_downloaded_read_and_answered(
    first, procurement, drive, reader
):
    standard_folder(drive, reader)
    answer = listed(first, procurement)

    done = read(first, procurement, answer["check_id"], ["f-oe", "f-a5-karang"])

    assert done["status"] == "READY"
    assert [f["name"] for f in done["files"]] == [
        "OE-Perbaikan-Dermaga.xlsx",
        "Form-A5-Karang.pdf",
    ]
    assert downloads(drive) == ["f-a5-karang", "f-oe"]
    # The files not chosen are not taken either.
    batch = take(first, done["check_id"]).json()["batch_id"]
    overview = first.get("/api/drive").json()
    (taken,) = [b for b in overview["batches"] if b["id"] == batch]
    assert [i["file"]["id"] for i in taken["items"]] == ["f-oe", "f-a5-karang"]


def test_a_choice_names_only_files_the_check_can_read(first, procurement, drive):
    drive.file("folder-a", "f-oe", "OE.xlsx", XLSX_MIME, book())
    drive.folder("sub", "Arsip Revisi", parent="folder-a")
    answer = listed(first, procurement)
    url = path(procurement, answer["check_id"]) + "/read"

    nothing = first.post(url, json={"file_ids": []})
    subfolder = first.post(url, json={"file_ids": ["sub"]})
    unknown = first.post(url, json={"file_ids": ["elsewhere"]})

    assert (nothing.status_code, nothing.json()["error"]["code"]) == (
        422,
        "NOTHING_CHOSEN",
    )
    assert subfolder.json()["error"]["code"] == "DRIVE_FILE_NOT_LISTED"
    assert unknown.json()["error"]["code"] == "DRIVE_FILE_NOT_LISTED"
    assert downloads(drive) == []


def test_periksa_lagi_chooses_new_changed_and_unread_files_only(
    application, first, procurement, drive, reader
):
    standard_folder(drive, reader)
    drive.file(
        "folder-a",
        "f-locked",
        "Penawaran-Terkunci.xlsx",
        XLSX_MIME,
        book("Terkunci"),
        can_download=False,
    )
    drive.folder("sub", "Arsip Revisi", parent="folder-a")
    answer = listed(first, procurement)
    done = read(
        first, procurement, answer["check_id"], ["f-oe", "f-a5-karang", "f-locked"]
    )
    batch = take(first, done["check_id"]).json()["batch_id"]
    # The documents of the batch are skipped, so the folder may be checked again.
    for file_id in ("f-oe", "f-a5-karang"):
        first.post(f"/api/drive/batches/{batch}/items/{file_id}/skip")
    drive.change("f-oe", book("RAB", marker="revisi"))
    drive.file(
        "folder-a",
        "f-a5-sinar",
        "Form-A5-Sinar.pdf",
        PDF_MIME,
        reader.knows(a5("PT Sinar Teluk Fiktif"), "PT Sinar Teluk Fiktif"),
    )

    again = listed(first, procurement, since=batch)

    assert {
        name: (item.get("before"), item["chosen"])
        for name, item in items(again).items()
    } == {
        "OE-Perbaikan-Dermaga.xlsx": ("CHANGED", True),
        "Form-A5-Karang.pdf": ("READ", False),
        "Penawaran-Karang-Bahari-Fiktif.xlsx": ("NOT_CHOSEN", False),
        "Penawaran-Terkunci.xlsx": ("NOT_READ", True),
        "Arsip Revisi": (None, False),
        "Form-A5-Sinar.pdf": ("NEW", True),
    }
    # Listing again downloads nothing.
    assert downloads(drive) == ["f-a5-karang", "f-oe"]


def test_a_form_a5_read_before_is_not_read_again_when_chosen_again(
    application, first, procurement, drive, reader
):
    standard_folder(drive, reader)
    answer = listed(first, procurement)
    done = read(first, procurement, answer["check_id"], ["f-a5-karang"])
    take(first, done["check_id"])
    extraction = application.state.drive_checks.extraction
    extraction.cache_entries = 0
    extraction._kept.clear()
    asked = []
    extract = reader.extract

    async def counted(content):
        asked.append(content)
        return await extract(content)

    reader.extract = counted

    again = listed(first, procurement)
    later = read(first, procurement, again["check_id"], ["f-a5-karang"])

    assert asked == []
    (form,) = later["files"]
    assert form["form_a5"]["vendor_name"] == "PT Karang Bahari Fiktif"


def test_coba_lagi_reads_a_failed_file_again_and_keeps_the_others(
    first, procurement, drive, reader
):
    from dataclasses import replace

    drive.file("folder-a", "f-oe", "OE-Dermaga.xlsx", XLSX_MIME, book())
    drive.file(
        "folder-a",
        "f-bid",
        "Penawaran-Karang-Bahari-Fiktif.xlsx",
        XLSX_MIME,
        book("Penawaran"),
        can_download=False,
    )
    answer = listed(first, procurement)
    done = read(first, procurement, answer["check_id"], ["f-oe", "f-bid"])
    assert [f["problem"] for f in done["files"]] == [None, "NOT_DOWNLOADABLE"]

    drive.items["f-bid"] = replace(drive.items["f-bid"], can_download=True)
    again = read(first, procurement, answer["check_id"], ["f-bid"])

    assert again["status"] == "READY"
    assert [(f["id"], f["problem"]) for f in again["files"]] == [
        ("f-oe", None),
        ("f-bid", None),
    ]
    assert again["files"][0] == done["files"][0]
    assert downloads(drive) == ["f-bid", "f-oe"]
    batch = take(first, answer["check_id"])
    assert batch.status_code == 201, batch.text
    retaken = first.post(
        path(procurement, answer["check_id"]) + "/read", json={"file_ids": ["f-oe"]}
    )
    assert (retaken.status_code, retaken.json()["error"]["code"]) == (
        409,
        "DRIVE_CHECK_TAKEN",
    )


def test_coba_lagi_reads_only_failed_files_and_batal_keeps_the_answer(
    first, procurement, drive, reader
):
    import asyncio

    drive.file("folder-a", "f-oe", "OE-Dermaga.xlsx", XLSX_MIME, book())
    drive.file(
        "folder-a",
        "f-bid",
        "Penawaran-Karang-Bahari-Fiktif.xlsx",
        XLSX_MIME,
        book("Penawaran"),
        can_download=False,
    )
    answer = listed(first, procurement)
    done = read(first, procurement, answer["check_id"], ["f-oe", "f-bid"])
    url = path(procurement, answer["check_id"])

    # A file that was read is not read again here.
    refused = first.post(url + "/read", json={"file_ids": ["f-oe"]})
    assert refused.json()["error"]["code"] == "DRIVE_FILE_NOT_FAILED"

    drive.gate = asyncio.Event()
    started = first.post(url + "/read", json={"file_ids": ["f-bid"]})
    assert started.json()["status"] == "RUNNING"
    assert first.delete(url).status_code == 204
    # Batal on Coba lagi leaves the answer as it was.
    assert settle(first, procurement, first.get(url).json()) == done


def test_a_file_read_before_is_not_sent_to_any_reader_again(
    application, first, procurement, drive, reader, finder
):
    drive.file(
        "folder-a",
        "f-drawing",
        "Gambar-Teknis.pdf",
        PDF_MIME,
        a5("tanpa nama"),
    )
    drive.file(
        "folder-a",
        "f-bid",
        "Penawaran-Tanpa-Nama.xlsx",
        XLSX_MIME,
        book("Penawaran", rows=("RINCIAN PENAWARAN", "Penyedia: CV Laut Fiktif")),
    )
    answer = listed(first, procurement)
    done = read(first, procurement, answer["check_id"], ["f-drawing", "f-bid"])
    assert done["files"][1]["vendor_name"] == "CV Laut Fiktif"
    extraction = application.state.drive_checks.extraction
    extraction.cache_entries = 0
    extraction._kept.clear()
    asked = []
    extract = reader.extract

    async def counted(content):
        asked.append(content)
        return await extract(content)

    reader.extract = counted
    finder.calls.clear()

    again = listed(first, procurement)
    later = read(first, procurement, again["check_id"], ["f-drawing", "f-bid"])

    assert asked == []
    assert finder.calls == []
    assert later["files"][1]["vendor_name"] == "CV Laut Fiktif"
    assert later["files"][0]["problem"] == "NOT_INPUT"
