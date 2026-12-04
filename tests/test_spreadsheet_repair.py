# ruff: noqa: F811  (the fixtures imported from test_spreadsheet_reading)
"""Repair rounds: when a check of a reading fails, the reader shows the AI the
rows that failed, with why, and uses its second answer only when more checks
pass and none newly fails.

Every workbook is built here with invented figures, and a fake AI gives the
first answer and each second answer the test decides. Expected labels are
worked out by hand in the test. Nothing here reaches Gemini.
"""

import asyncio
import json

import pytest

from app.modules.extraction.contracts import ExtractionFailed
from tests.test_spreadsheet_checks import keterangan, line, rab
from tests.test_spreadsheet_reading import (  # noqa: F401  (fixtures)
    COLUMNS,
    HEADER,
    lines,
    number,
    read,
    row,
    rows_of,
    sheet,
    start,
    text,
    value,
    workbook,
)


def answer(*rows) -> dict:
    """The fake AI's first answer for the RAB table: (row, kind, parent…)."""
    return {
        "document_kind": "OE",
        "price_groups": 1,
        "summary_sheets": [],
        "tables": [
            {
                "sheet": "RAB",
                "header_rows": [3],
                "columns": COLUMNS,
                "rows": lines(*rows),
            }
        ],
    }


def repaired(text: str, columns=COLUMNS) -> dict:
    """A second answer: the table's columns and the lines of the rows sent."""
    return {"columns": columns, "rows": text}


def ai(first: dict, *repairs: dict):
    """Answers a first request with `first` and each repair request with the
    next of `repairs`."""
    second = iter(repairs)

    def answer_to(request):
        if "repair" in json.loads(request.content):
            return next(second)
        return first

    return answer_to


def repairs_of(fake) -> list[dict]:
    return [
        sent["repair"]
        for request in fake.requests
        if "repair" in (sent := json.loads(request.content))
    ]


def checks(read_row: dict) -> list[str]:
    return [check["code"] for check in read_row.get("checks", [])]


def table_of(response) -> dict:
    assert response.status_code == 200, response.text
    (table,) = response.json()["sheets"]
    return table


# One Kelompok Pekerjaan whose subtotal the first answer reads as an item.
# Material 2 x 1.000 = 2.000 and 1 x 3.000 = 3.000, Jumlah I 5.000;
# Jasa 2 x 500 = 1.000 and 1 x 1.000 = 1.000, Jumlah I 2.000.
SUBTOTAL_READ_AS_ITEM = workbook(
    rab(
        line(4, "I", "PERSIAPAN"),
        line(5, "1", "Mobilisasi", "2", "ls", "1000", "500", "2000", "1000"),
        line(6, "2", "Direksi keet", "1", "ls", "3000", "1000", "3000", "1000"),
        line(7, "", "Jumlah I", None, None, None, None, "5000", "2000"),
        line(8, "", "TOTAL", None, None, None, None, "5000", "2000"),
    )
)
FIRST = answer(
    (4, "GROUP", None),
    (5, "ITEM", 4),
    (6, "ITEM", 4),
    # Read as an Item Pekerjaan: priced without a Volume or Satuan, and
    # counted twice in the total (10.000 + 4.000 against 5.000 + 2.000).
    (7, "ITEM", 4),
    (8, "TOTAL", None),
)


def test_a_repair_that_makes_every_check_pass_is_used(start, caplog):
    client, fake = start(ai(FIRST, repaired("4 G0\n7 S1\n8 T0")))

    with caplog.at_level("INFO", logger="app.extraction"):
        table = table_of(read(client, SUBTOTAL_READ_AS_ITEM))

    rows = {r["sourceRow"]: r for r in table["rows"]}
    assert rows[7]["kind"] == "SUBTOTAL" and rows[7]["parentId"] == "RAB:r4"
    assert [checks(r) for r in table["rows"]] == [[]] * 5
    assert table["warnings"] == []
    # The failed rows went out, with the rows they hang under and the rows
    # the failed total sums; the items that passed did not.
    (sent,) = repairs_of(fake)
    assert sent["sheet"] == "RAB" and sent["columns"] == COLUMNS
    assert [h["row"] for h in sent["headings"]] == [3]
    asked = [
        (r["row"], r.get("line"), len(r.get("problems", []))) for r in sent["rows"]
    ]
    assert asked == [
        (4, "4 G0", 0),
        (7, "7 I1", 2),
        (8, "8 T0", 1),
    ]
    # Tokens of both requests (1.200, 340 and 56 each).
    (logged,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("SPREADSHEET")
    ]
    assert logged.startswith(
        "SPREADSHEET_READ provider=fake model=fake-structure-1 "
        "input_tokens=2400 output_tokens=680 thinking_tokens=112 seconds="
    )
    assert logged.endswith(" repairs=1 failed_checks=3>0")


def test_a_repair_that_fixes_one_check_and_breaks_another_is_not_used(start):
    # Row 7 answered as the subtotal it is, but the TOTAL row left out: it
    # prints 5.000 and 2.000, so it is a priced row outside the table.
    client, fake = start(ai(FIRST, repaired("4 G0\n7 S1")))

    table = table_of(read(client, SUBTOTAL_READ_AS_ITEM))

    rows = {r["sourceRow"]: r for r in table["rows"]}
    assert rows[7]["kind"] == "ITEM" and rows[8]["kind"] == "TOTAL"
    assert checks(rows[7]) == ["VOLUME_MISSING", "UNIT_MISSING"]
    assert table["warnings"] == [
        "Total akhir tidak sama dengan jumlah Kelompok Pekerjaan."
    ]
    # Nothing got better, so no second round.
    assert len(fake.requests) == 2


# The file computes a Jumlah wrong: Material 2 x 1.000 = 2.000, printed 2.500.
WRONG_IN_THE_FILE = workbook(
    rab(
        line(4, "I", "PERSIAPAN"),
        line(5, "1", "Mobilisasi", "2", "ls", "1000", "500", "2500", "1000"),
        line(6, "2", "Direksi keet", "1", "ls", "3000", "1000", "3000", "1000"),
    )
)
WRONG_FIRST = answer((4, "GROUP", None), (5, "ITEM", 4), (6, "ITEM", 4))


def test_an_amount_the_file_computes_wrong_keeps_its_label_and_its_figure(start):
    client, fake = start(ai(WRONG_FIRST, repaired("4 G0\n5 I1")))

    table = table_of(read(client, WRONG_IN_THE_FILE))

    rows = {r["sourceRow"]: r for r in table["rows"]}
    assert checks(rows[5]) == ["MATERIAL_AMOUNT"]
    assert rows[5]["material"] == value("2500", "G5")
    (sent,) = repairs_of(fake)
    assert [(r["row"], r.get("line")) for r in sent["rows"]] == [
        (4, "4 G0"),
        (5, "5 I1"),
    ]
    assert sent["rows"][1]["problems"] == [
        "volume x Material unit price is not the Material amount"
    ]


@pytest.mark.parametrize(
    "again",
    [
        pytest.param("4 G0\n5 D1", id="keterangan"),
        pytest.param("4 G0\n5 G1", id="kelompok-without-work"),
        pytest.param("4 G0\n5 N0", id="catatan"),
        # Without its Harga Satuan Material column, the Harga Satuan is worked
        # out from the Jumlah, and a worked-out one is never checked.
        pytest.param(
            repaired("4 G0\n5 I1", columns=[c for c in COLUMNS if c["column"] != "E"]),
            id="unit-price-column-dropped",
        ),
    ],
)
def test_an_item_answered_again_as_a_row_whose_figures_go_unchecked_is_not_used(
    start, again
):
    # Its Jumlah is no longer checked, and nothing else changes: the check did
    # not pass, it went away.
    second = again if isinstance(again, dict) else repaired(again)
    client, _ = start(ai(WRONG_FIRST, second))

    rows = rows_of(read(client, WRONG_IN_THE_FILE))

    assert rows[5]["kind"] == "ITEM"
    assert checks(rows[5]) == ["MATERIAL_AMOUNT"]


# Two Kelompok Pekerjaan whose subtotals the first answer reads as items, and
# a Jumlah the file computes wrong: Material 2 x 100 = 200, printed 300.
# Jumlah I: Material 2.000 + 3.000 = 5.000, Jasa 1.000 + 1.000 = 2.000.
# Jumlah II: Material 400 + 300 = 700, Jasa 0; TOTAL 5.700 and 2.000.
TWO_GROUPS = workbook(
    rab(
        line(4, "I", "PERSIAPAN"),
        line(5, "1", "Mobilisasi", "2", "ls", "1000", "500", "2000", "1000"),
        line(6, "2", "Direksi keet", "1", "ls", "3000", "1000", "3000", "1000"),
        line(7, "", "Jumlah I", None, None, None, None, "5000", "2000"),
        line(8, "II", "GALIAN"),
        line(9, "1", "Galian tanah", "4", "m3", "100", None, "400"),
        line(10, "2", "Urugan pasir", "2", "m3", "100", None, "300"),
        line(11, "", "Jumlah II", None, None, None, None, "700"),
        line(12, "", "TOTAL", None, None, None, None, "5700", "2000"),
    )
)
TWO_FIRST = answer(
    (4, "GROUP", None),
    (5, "ITEM", 4),
    (6, "ITEM", 4),
    (7, "ITEM", 4),
    (8, "GROUP", None),
    (9, "ITEM", 8),
    (10, "ITEM", 8),
    (11, "ITEM", 8),
    (12, "TOTAL", None),
)


def test_at_most_two_rounds_are_sent_and_what_still_fails_keeps_its_label(
    start, caplog
):
    client, fake = start(
        ai(
            TWO_FIRST,
            # The first round answers Jumlah I right only.
            repaired("4 G0\n7 S1\n8 G0\n10 I1\n11 I1\n12 T0"),
            # The second answers Jumlah II right too.
            repaired("4 G0\n8 G0\n10 I1\n11 S1\n12 T0"),
            # A third round would answer this; it is never asked.
            repaired("4 G0\n8 G0\n10 I1\n11 S1\n12 T0"),
        )
    )

    with caplog.at_level("INFO", logger="app.extraction"):
        table = table_of(read(client, TWO_GROUPS))

    rows = {r["sourceRow"]: r for r in table["rows"]}
    assert (rows[7]["kind"], rows[11]["kind"]) == ("SUBTOTAL", "SUBTOTAL")
    assert {r: checks(line) for r, line in rows.items() if checks(line)} == {
        10: ["MATERIAL_AMOUNT"]
    }
    assert rows[10]["material"] == value("300", "G10")
    assert table["warnings"] == []
    first, second = repairs_of(fake)
    assert [r["row"] for r in first["rows"]] == [4, 7, 8, 10, 11, 12]
    assert [r["row"] for r in second["rows"]] == [4, 8, 10, 11, 12]
    assert len(fake.requests) == 3
    # Rows 7 and 11 lack a Volume and a Satuan, row 10 its Material, and the
    # total: 6 failed, 1 still fails.
    (logged,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("SPREADSHEET")
    ]
    assert "input_tokens=3600 output_tokens=1020 thinking_tokens=168" in logged
    assert logged.endswith(" repairs=2 failed_checks=6>1")


def test_a_file_that_passes_every_check_at_once_is_asked_once(start, caplog):
    passing = answer(
        (4, "GROUP", None),
        (5, "ITEM", 4),
        (6, "ITEM", 4),
        (7, "SUBTOTAL", 4),
        (8, "TOTAL", None),
    )
    client, fake = start(ai(passing), model="fake-structure-2")

    with caplog.at_level("INFO", logger="app.extraction"):
        table = table_of(read(client, SUBTOTAL_READ_AS_ITEM))

    assert [checks(r) for r in table["rows"]] == [[]] * 5
    assert len(fake.requests) == 1
    (logged,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("SPREADSHEET")
    ]
    assert "repairs=" not in logged


def test_the_answer_kept_is_the_repaired_one_and_is_not_repaired_again(start):
    client, fake = start(ai(FIRST, repaired("4 G0\n7 S1\n8 T0")))
    read(client, SUBTOTAL_READ_AS_ITEM)
    wrong, wrong_ai = start(
        ai(WRONG_FIRST, repaired("4 G0\n5 I1")), model="fake-structure-3"
    )
    read(wrong, WRONG_IN_THE_FILE)

    again = rows_of(read(client, SUBTOTAL_READ_AS_ITEM))
    still_wrong = rows_of(read(wrong, WRONG_IN_THE_FILE))

    assert again[7]["kind"] == "SUBTOTAL"
    # The label of the file's own error stays, and costs no request again.
    assert checks(still_wrong[5]) == ["MATERIAL_AMOUNT"]
    assert (len(fake.requests), len(wrong_ai.requests)) == (2, 2)


@pytest.mark.parametrize(
    "fails",
    [
        pytest.param(ExtractionFailed("PROVIDER_UNAVAILABLE"), id="ai-fails"),
        pytest.param({"rows": "7 S1"}, id="broken-answer"),
        pytest.param("too-late", id="deadline"),
    ],
)
def test_a_repair_that_gets_no_answer_leaves_the_first_reading(start, fails, caplog):
    async def answer_to(request):
        if "repair" not in json.loads(request.content):
            return FIRST
        if isinstance(fails, Exception):
            raise fails
        if fails == "too-late":
            await asyncio.sleep(5)
        return fails

    client, fake = start(answer_to, spreadsheet_deadline_seconds=0.5)

    with caplog.at_level("INFO", logger="app.extraction"):
        table = table_of(read(client, SUBTOTAL_READ_AS_ITEM))

    rows = {r["sourceRow"]: r for r in table["rows"]}
    assert checks(rows[7]) == ["VOLUME_MISSING", "UNIT_MISSING"]
    # A repair that fails or is broken is sent once more; a late one is not.
    assert len(repairs_of(fake)) == (1 if fails == "too-late" else 2)
    (logged,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("SPREADSHEET")
    ]
    assert logged.startswith("SPREADSHEET_READ ")
    assert logged.endswith(" repairs=1 failed_checks=3>3")


# A subtotal the file sums wrong: 2.000 + 3.000 is 5.000, printed 6.000.
SUBTOTAL_WRONG_IN_THE_FILE = workbook(
    rab(
        line(4, "I", "PERSIAPAN"),
        line(5, "1", "Mobilisasi", "2", "ls", "1000", None, "2000"),
        line(6, "2", "Direksi keet", "1", "ls", "3000", None, "3000"),
        line(7, "", "Jumlah I", None, None, None, None, "6000"),
    )
)
# Numbers that skip: 1, then 3.
NUMBER_WRONG_IN_THE_FILE = workbook(
    rab(
        line(4, "I", "PERSIAPAN"),
        line(5, "1", "Mobilisasi", "2", "ls", "1000", None, "2000"),
        line(6, "3", "Direksi keet", "1", "ls", "3000", None, "3000"),
    )
)

# A parent with no Volume of its own that the file prices wrong: its Jasa is
# 250.000, the row under it 2 x 150.000 = 300.000.
PARENT_WRONG_IN_THE_FILE = workbook(
    rab(
        line(4, "I", "PERSIAPAN"),
        line(5, "1", "Papan nama", None, "ls", None, None, None, "250000"),
        line(6, "a.", "Rangka", "2", "bh", None, "150000", None, "300000"),
    )
)


@pytest.mark.parametrize(
    ("content", "first", "again", "labelled", "code"),
    [
        pytest.param(
            PARENT_WRONG_IN_THE_FILE,
            answer((4, "GROUP", None), (5, "ITEM", 4), (6, "ITEM", 5)),
            # The parent given the Volume of the row under it: an Item
            # Pekerjaan with its own Volume is no longer compared.
            repaired("4 G0\n5 I1 VOLUME=C6\n6 I2"),
            5,
            "PARENT_TOTAL",
            id="parent-given-a-volume",
        ),
        pytest.param(
            SUBTOTAL_WRONG_IN_THE_FILE,
            answer(
                (4, "GROUP", None), (5, "ITEM", 4), (6, "ITEM", 4), (7, "SUBTOTAL", 4)
            ),
            # The subtotal answered as a catatan: no subtotal left to compare.
            repaired("4 G0\n5 I1\n6 I1\n7 N0"),
            4,
            "GROUP_TOTAL",
            id="subtotal-as-catatan",
        ),
        pytest.param(
            NUMBER_WRONG_IN_THE_FILE,
            WRONG_FIRST,
            # The numbering column dropped: no number left to follow.
            repaired("4 G0\n6 I1", columns=COLUMNS[1:]),
            6,
            "NUMBER_ORDER",
            id="number-column-dropped",
        ),
    ],
)
def test_a_repair_that_takes_away_what_a_check_compares_is_not_used(
    start, content, first, again, labelled, code
):
    client, _ = start(ai(first, again))

    rows = rows_of(read(client, content))

    assert checks(rows[labelled]) == [code]


# Two detail tables: on RAB the subtotal read as an item, which the repair
# answers right; on SIPIL a Jumlah the file computes wrong, which the repair
# tries to hide as a Keterangan.
TWO_TABLES = workbook(
    rab(
        line(4, "I", "PERSIAPAN"),
        line(5, "1", "Mobilisasi", "2", "ls", "1000", "500", "2000", "1000"),
        line(6, "2", "Direksi keet", "1", "ls", "3000", "1000", "3000", "1000"),
        line(7, "", "Jumlah I", None, None, None, None, "5000", "2000"),
        line(8, "", "TOTAL", None, None, None, None, "5000", "2000"),
    ),
    sheet(
        "SIPIL",
        HEADER,
        line(4, "I", "GALIAN"),
        line(5, "1", "Galian tanah", "2", "m3", "1000", "500", "2500", "1000"),
    ),
)


def test_each_table_is_repaired_apart_and_one_not_bettered_is_not_asked_again(start):
    first = FIRST | {
        "tables": [
            FIRST["tables"][0],
            FIRST["tables"][0] | {"sheet": "SIPIL", "rows": "4 G0\n5 I1"},
        ]
    }

    def answer_to(request):
        sent = json.loads(request.content)
        if "repair" not in sent:
            return first
        if sent["repair"]["sheet"] == "RAB":
            return repaired("4 G0\n7 S1\n8 T0")
        return repaired("4 G0\n5 D1")

    client, fake = start(answer_to)

    response = read(client, TWO_TABLES)

    assert response.status_code == 200, response.text
    rab_table, sipil = response.json()["sheets"]
    assert [checks(r) for r in rab_table["rows"]] == [[]] * 5
    assert {r["sourceRow"]: r["kind"] for r in sipil["rows"]} == {
        4: "CATEGORY",
        5: "ITEM",
    }
    assert checks(sipil["rows"][1]) == ["MATERIAL_AMOUNT"]
    # One round of two requests; SIPIL's repair was not used, so it is not
    # sent again, and RAB has nothing left to repair.
    assert sorted(r["sheet"] for r in repairs_of(fake)) == ["RAB", "SIPIL"]
    assert len(fake.requests) == 3


# Volume in C, and the first answer gives column I the Volume role too: I
# holds 3 where C holds 2. Material 2 x 1.000 = 2.000, as printed.
TWO_VOLUMES = workbook(
    rab(
        line(4, "I", "PERSIAPAN"),
        row(
            5,
            text("A5", "1"),
            text("B5", "Mobilisasi"),
            number("C5", "2"),
            text("D5", "ls"),
            number("E5", "1000"),
            number("G5", "2000"),
            number("I5", "3"),
        ),
    )
)
TWO_VOLUMES_FIRST = answer((4, "GROUP", None), (5, "ITEM", 4))
TWO_VOLUMES_FIRST["tables"][0]["columns"] = [
    *COLUMNS,
    {"column": "I", "role": "VOLUME"},
]


@pytest.mark.parametrize(
    ("again", "labelled"),
    [
        # The second Volume column dropped: the row still reads its Volume
        # from C, and the label goes.
        pytest.param(repaired("4 G0\n5 I1"), False, id="column-dropped"),
        # Answered as a catatan, the row reads nothing: the label stays.
        pytest.param(
            repaired("4 G0\n5 N0", columns=TWO_VOLUMES_FIRST["tables"][0]["columns"]),
            True,
            id="row-as-catatan",
        ),
    ],
)
def test_a_role_given_to_two_columns_is_repaired_by_dropping_one(
    start, again, labelled
):
    client, fake = start(ai(TWO_VOLUMES_FIRST, again))

    rows = rows_of(read(client, TWO_VOLUMES))

    assert rows[5]["kind"] == "ITEM"
    assert rows[5]["volume"] == value("2", "C5")
    assert checks(rows[5]) == (["REPEATED_COLUMN"] if labelled else [])
    (sent,) = repairs_of(fake)
    assert sent["rows"][1]["problems"] == [
        "a role given to several columns, which hold different values in this "
        "row; the leftmost was read"
    ]


# Kelompok II holds Galian (2 x 1.000 = 2.000) and a part of its own, 2
# PEKERJAAN URUGAN, with Urugan pasir (1 x 2.000 = 2.000): Jumlah II 4.000.
# Kelompok I: 1.000 + 2.000 = 3.000. TOTAL 7.000.
SUBTOTAL_OF_A_LARGER_KELOMPOK = workbook(
    rab(
        line(4, "I", "PERSIAPAN"),
        line(5, "1", "Mobilisasi", "1", "ls", "1000", None, "1000"),
        keterangan(6, "Termasuk demobilisasi"),
        line(7, "2", "Direksi keet", "1", "ls", "2000", None, "2000"),
        keterangan(8, "Ukuran 3 x 4 m"),
        line(9, "", "Jumlah I", None, None, None, None, "3000"),
        line(10, "II", "SIPIL"),
        line(11, "1", "Galian", "2", "m3", "1000", None, "2000"),
        keterangan(12, "Kedalaman 1 m"),
        line(13, "2", "PEKERJAAN URUGAN"),
        line(14, "a", "Urugan pasir", "1", "m3", "2000", None, "2000"),
        keterangan(15, "Pasir urug"),
        line(16, "", "Jumlah II", None, None, None, None, "4000"),
        line(17, "", "TOTAL", None, None, None, None, "7000"),
    )
)
# Its part read as a Kelompok of its own: Jumlah II, at the top level after
# it, is neither that Kelompok's 2.000 nor the whole 7.000. TOTAL is still
# the whole.
PART_AS_KELOMPOK = answer(
    (4, "GROUP", None),
    (5, "ITEM", 4),
    (6, "DETAIL", 5),
    (7, "ITEM", 4),
    (8, "DETAIL", 7),
    (9, "SUBTOTAL", 4),
    (10, "GROUP", None),
    (11, "ITEM", 10),
    (12, "DETAIL", 11),
    (13, "GROUP", None),
    (14, "ITEM", 13),
    (15, "DETAIL", 14),
    (16, "SUBTOTAL", None),
    (17, "TOTAL", None),
)


@pytest.mark.parametrize(
    ("again", "labelled"),
    [
        # The part under Kelompok II: Jumlah II is its subtotal.
        pytest.param("13 G1\n14 I2\n16 S0", False, id="part-under-its-kelompok"),
        # Jumlah II as a catatan, or as a grand total: no longer compared.
        pytest.param("13 G0\n14 I1\n16 N0", True, id="subtotal-as-catatan"),
        pytest.param("13 G0\n14 I1\n16 T0", True, id="subtotal-as-grand-total"),
    ],
)
def test_a_top_level_subtotal_unlike_the_kelompok_above_it_is_asked_again(
    start, again, labelled
):
    client, fake = start(ai(PART_AS_KELOMPOK, repaired(again)))

    table = table_of(read(client, SUBTOTAL_OF_A_LARGER_KELOMPOK))

    rows = {r["sourceRow"]: r for r in table["rows"]}
    assert rows[16]["kind"] == "SUBTOTAL"
    assert checks(rows[16]) == (["TOP_SUBTOTAL"] if labelled else [])
    assert [r for r, found in rows.items() if checks(found) and r != 16] == []
    assert table["warnings"] == []
    # The subtotal went out with the Kelompok above it and that Kelompok's work.
    (sent,) = repairs_of(fake)
    assert [(r["row"], r.get("line"), r.get("problems")) for r in sent["rows"]] == [
        (13, "13 G0", None),
        (14, "14 I1", None),
        (
            16,
            "16 S0",
            [
                "a subtotal at the top level that is neither the sum of the work of "
                "the group above it nor of the whole table"
            ],
        ),
    ]


NUMBER_PROBLEM = (
    "its number does not follow the one before it under its parent, or it is the"
    " first under its parent and not the first of its numbering (1, a, A, i, I, or"
    " 4.1 under 4)"
)


@pytest.mark.parametrize(
    ("first_numbers", "first", "again", "labels", "sent"),
    [
        pytest.param(
            # Urugan read as a part of Galian: the first number under Galian is
            # 2. The second answer reads it under the Kelompok, as it is.
            ("1", "2"),
            answer((4, "GROUP", None), (5, "ITEM", 4), (6, "ITEM", 5)),
            "4 G0\n5 I1\n6 I1",
            {},
            [(4, None), (5, None), (6, [NUMBER_PROBLEM])],
            id="misread",
        ),
        pytest.param(
            # The file itself starts Kelompok I at 2: the label stays.
            ("2", "3"),
            answer((4, "GROUP", None), (5, "ITEM", 4), (6, "ITEM", 4)),
            "4 G0\n5 I1",
            {5: ["NUMBER_ORDER"]},
            [(4, None), (5, [NUMBER_PROBLEM])],
            id="in-the-file",
        ),
    ],
)
def test_a_first_number_that_is_not_the_first_is_asked_again(
    start, first_numbers, first, again, labels, sent
):
    galian, urugan = first_numbers
    content = workbook(
        rab(
            line(4, "I", "SIPIL"),
            line(5, galian, "Galian", "2", "m3", "1000", None, "2000"),
            line(6, urugan, "Urugan", "1", "m3", "3000", None, "3000"),
        )
    )
    client, fake = start(ai(first, repaired(again)))

    rows = rows_of(read(client, content))

    assert rows[6]["parentId"] == "RAB:r4"
    assert {r: checks(found) for r, found in rows.items() if checks(found)} == labels
    # The row went out with the rows it hangs under.
    (asked,) = repairs_of(fake)
    assert [(r["row"], r.get("problems")) for r in asked["rows"]] == sent


# Numbered on across Kelompok Pekerjaan, with a grand total only:
# 1.000 + 2.000 + 2 x 1.000 + 3.000 = 8.000.
NUMBERED_ON = workbook(
    rab(
        line(4, "I", "PERSIAPAN"),
        line(5, "1", "Mobilisasi", "1", "ls", "1000", None, "1000"),
        line(6, "2", "Direksi keet", "1", "ls", "2000", None, "2000"),
        line(7, "II", "SIPIL"),
        line(8, "3", "Galian", "2", "m3", "1000", None, "2000"),
        line(9, "4", "Urugan", "1", "m3", "3000", None, "3000"),
        line(10, "", "TOTAL", None, None, None, None, "8000"),
    )
)


def test_a_number_label_does_not_go_by_answering_its_kelompok_as_a_catatan(start):
    first = answer(
        (4, "GROUP", None),
        (5, "ITEM", 4),
        (6, "ITEM", 4),
        (7, "GROUP", None),
        (8, "ITEM", 7),
        (9, "ITEM", 7),
        (10, "TOTAL", None),
    )
    # Kelompok II as a catatan: Galian and Urugan would hang under Kelompok I
    # as 3 and 4, in order, and the total still sums them.
    client, fake = start(ai(first, repaired("7 N0\n8 I1")))

    rows = rows_of(read(client, NUMBERED_ON))

    assert rows[7]["kind"] == "CATEGORY"
    assert rows[8]["parentId"] == "RAB:r7"
    assert {r: checks(found) for r, found in rows.items() if checks(found)} == {
        8: ["NUMBER_ORDER"]
    }
    (asked,) = repairs_of(fake)
    assert [r["row"] for r in asked["rows"]] == [7, 8]
