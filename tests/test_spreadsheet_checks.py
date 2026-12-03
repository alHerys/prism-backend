# ruff: noqa: F811  (the fixtures imported from test_spreadsheet_reading)
"""The checks a reading carries: arithmetic and structure, as labels.

Every workbook is built here with invented figures; a fake AI answers its
structure. Each expected figure and label is worked out by hand in the test,
never recomputed the way the code does. Nothing here reaches Gemini.
"""

import base64

import pytest

from tests.test_spreadsheet_reading import (  # noqa: F401  (fixtures)
    ANSWER,
    COLUMNS,
    HEADER,
    RAB,
    STYLES,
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
from tests.test_stored_documents import PROCUREMENT


def line(r: int, no: str, description: str, *figures, hidden=False) -> str:
    """One row of the RAB layout: No, Uraian, then Vol, Sat, Harga Satuan
    Material and Jasa, Jumlah Material and Jasa (columns C to H). None leaves a
    cell empty; the unit is text, every other figure a number."""
    cells = [text(f"A{r}", no), text(f"B{r}", description)]
    for column, figure in zip("CDEFGH", figures, strict=False):
        if figure is None:
            continue
        address = f"{column}{r}"
        cells.append(
            text(address, figure) if column == "D" else number(address, figure)
        )
    return row(r, *cells, hidden=hidden)


def rab(*lines: str) -> dict:
    return sheet("RAB", HEADER, *lines)


def answer(*rows, columns=COLUMNS, sheet_name="RAB", **top) -> dict:
    """The fake AI's answer for one table: (row, kind, parent[, (role, cell)…])."""
    return {
        "document_kind": "OE",
        "price_groups": 1,
        "summary_sheets": [],
        "tables": [
            {
                "sheet": sheet_name,
                "header_rows": [3],
                "columns": columns,
                "rows": lines(*rows),
            }
        ],
    } | top


def checks(read_row: dict) -> list[dict]:
    return read_row.get("checks", [])


# --- Item Pekerjaan: volume x harga satuan = jumlah ------------------------------


def test_volume_times_unit_price_that_is_not_the_amount_is_labelled_per_side(start):
    content = workbook(
        rab(
            line(4, "I", "PERSIAPAN"),
            # Material 2 x 1.500.000 = 3.000.000, as printed.
            # Jasa 2 x 250.000,5 = 500.001, but 500.010 is printed.
            line(
                5,
                "1",
                "Mobilisasi",
                "2",
                "ls",
                "1500000",
                "250000.5",
                "3000000",
                "500010",
            ),
        )
    )
    client, _ = start(answer((4, "GROUP", None), (5, "ITEM", 4)))

    rows = rows_of(read(client, content))

    assert checks(rows[5]) == [
        {"code": "SERVICES_AMOUNT", "reason": "Volume × harga Jasa ≠ jumlah"}
    ]
    # The file's figures stay as printed.
    assert rows[5]["services"] == value("500010", "H5")
    assert rows[5]["unitPrice"]["services"] == value("250000.5", "F5")
    assert checks(rows[4]) == []


def test_a_difference_that_goes_when_both_sides_are_rounded_to_rupiah_is_no_label(
    start,
):
    content = workbook(
        rab(
            line(4, "I", "PERSIAPAN"),
            # 3 x 333.333,33 = 999.999,99 -> 1.000.000; printed 1.000.000.
            line(5, "1", "Galian", "3", "m3", "333333.33", None, "1000000"),
            # 1 x 100,5 = 100,5 -> 101; printed 101,4 -> 101.
            line(6, "2", "Urugan", "1", "m3", "100.5", None, "101.4"),
            # 1 x 100,4 = 100,4 -> 100; printed 100,6 -> 101: a label.
            line(7, "3", "Pemadatan", "1", "m2", "100.4", None, "100.6"),
        )
    )
    client, _ = start(
        answer((4, "GROUP", None), (5, "ITEM", 4), (6, "ITEM", 4), (7, "ITEM", 4))
    )

    rows = rows_of(read(client, content))

    assert (checks(rows[5]), checks(rows[6])) == ([], [])
    assert checks(rows[7]) == [
        {"code": "MATERIAL_AMOUNT", "reason": "Volume × harga Material ≠ jumlah"}
    ]


PRICE_COLUMNS = [
    {"column": "A", "role": "NUMBER"},
    {"column": "B", "role": "DESCRIPTION"},
    {"column": "C", "role": "VOLUME"},
    {"column": "D", "role": "UNIT"},
    {"column": "E", "role": "UNIT_PRICE_MATERIAL"},
    {"column": "F", "role": "UNIT_PRICE_SERVICES"},
]


def test_a_blank_amount_beside_a_priced_volume_is_labelled_when_amounts_are_printed(
    start,
):
    content = workbook(
        rab(
            line(4, "I", "PERSIAPAN"),
            # Material 2 x 100.000 = 200.000, but the Jumlah is left blank;
            # Jasa 2 x 50.000 = 100.000, as printed.
            line(5, "1", "Mobilisasi", "2", "ls", "100000", "50000", None, "100000"),
            # Both Jumlah printed.
            line(6, "2", "Direksi keet", "1", "ls", "10000", "5000", "10000", "5000"),
        )
    )
    with_amounts, _ = start(answer((4, "GROUP", None), (5, "ITEM", 4), (6, "ITEM", 4)))
    # Another model, so that the same file is read again rather than kept.
    without, _ = start(
        answer(
            (4, "GROUP", None), (5, "ITEM", 4), (6, "ITEM", 4), columns=PRICE_COLUMNS
        ),
        model="fake-structure-2",
    )

    assert checks(rows_of(read(with_amounts, content))[5]) == [
        {"code": "MATERIAL_AMOUNT", "reason": "Volume × harga Material ≠ jumlah"}
    ]
    # No Jumlah column: nothing to compare with.
    assert checks(rows_of(read(without, content))[5]) == []


# A Rincian Penawaran with one price: Harga Gabungan.
COMBINED_HEADER = row(
    3,
    text("A3", "No"),
    text("B3", "Deskripsi"),
    text("C3", "Qty"),
    text("D3", "Satuan"),
    text("E3", "Harga"),
    text("F3", "Total"),
)
COMBINED_COLUMNS = [
    {"column": "A", "role": "NUMBER"},
    {"column": "B", "role": "DESCRIPTION"},
    {"column": "C", "role": "VOLUME"},
    {"column": "D", "role": "UNIT"},
    {"column": "E", "role": "UNIT_PRICE_COMBINED"},
    {"column": "F", "role": "AMOUNT_COMBINED"},
]


def combined_line(r: int, no: str, description: str, *figures) -> str:
    """Qty, Satuan, Harga, Total in columns C to F."""
    cells = [text(f"A{r}", no), text(f"B{r}", description)]
    for column, figure in zip("CDEF", figures, strict=False):
        if figure is not None:
            address = f"{column}{r}"
            cells.append(
                text(address, figure) if column == "D" else number(address, figure)
            )
    return row(r, *cells)


def test_harga_gabungan_is_checked_against_its_one_price_column(start):
    content = workbook(
        sheet(
            "Rincian",
            COMBINED_HEADER,
            combined_line(4, "A", "PEKERJAAN SIPIL"),
            # 10 x 50.000 = 500.000, as printed.
            combined_line(5, "1", "Bongkar paving", "10", "m2", "50000", "500000"),
            # 4 x 12.500 = 50.000, but 55.000 is printed.
            combined_line(6, "2", "Pasang paving", "4", "m2", "12500", "55000"),
        )
    )
    client, _ = start(
        answer(
            (4, "GROUP", None),
            (5, "ITEM", 4),
            (6, "ITEM", 4),
            columns=COMBINED_COLUMNS,
            sheet_name="Rincian",
            document_kind="VENDOR_BID",
        )
    )

    rows = rows_of(read(client, content, role="VENDOR_BID"))

    assert (rows[5]["scope"], checks(rows[5])) == ("COMBINED", [])
    assert checks(rows[6]) == [
        {"code": "COMBINED_AMOUNT", "reason": "Volume × harga ≠ jumlah"}
    ]
    assert rows[6]["combined"] == value("55000", "F6")


# --- Harga Satuan the file does not print ---------------------------------------

AMOUNT_COLUMNS = [
    {"column": "A", "role": "NUMBER"},
    {"column": "B", "role": "DESCRIPTION"},
    {"column": "C", "role": "VOLUME"},
    {"column": "D", "role": "UNIT"},
    {"column": "G", "role": "AMOUNT_MATERIAL"},
    {"column": "H", "role": "AMOUNT_SERVICES"},
]


def derived(amount: str, cell: str) -> dict:
    return value(amount, cell, derived=True)


def test_a_unit_price_only_the_amount_gives_is_amount_over_volume_and_marked(start):
    content = workbook(
        rab(
            line(4, "I", "PERSIAPAN"),
            line(5, "1", "Galian", "3", "m3", None, None, "1000000", "500000"),
            line(6, "2", "Urugan", "4", "m3", None, None, "1000000"),
        )
    )
    client, _ = start(
        answer(
            (4, "GROUP", None), (5, "ITEM", 4), (6, "ITEM", 4), columns=AMOUNT_COLUMNS
        )
    )

    rows = rows_of(read(client, content))

    # 1.000.000 / 3 and 500.000 / 3, to 15 significant digits (half up), as
    # Excel shows a figure; 1.000.000 / 4 is exact.
    assert rows[5]["unitPrice"] == {
        "material": derived("333333.333333333", "G5"),
        "services": derived("166666.666666667", "H5"),
    }
    assert rows[6]["unitPrice"] == {
        "material": derived("250000", "G6"),
        "services": {"state": "BLANK", "value": None, "cell": "H6"},
    }
    assert (checks(rows[5]), checks(rows[6])) == ([], [])
    assert rows[5]["material"] == value("1000000", "G5")


def test_a_blank_unit_price_beside_a_printed_amount_is_derived_too(start):
    content = workbook(
        rab(
            line(4, "I", "PERSIAPAN"),
            # A lump sum: 1 ls, Jumlah Material 5.000.000, no Harga Satuan.
            line(5, "1", "Biaya K3", "1", "ls", None, None, "5000000"),
        )
    )
    client, _ = start(answer((4, "GROUP", None), (5, "ITEM", 4)))

    rows = rows_of(read(client, content))

    assert rows[5]["unitPrice"] == {
        "material": derived("5000000", "G5"),
        "services": {"state": "BLANK", "value": None, "cell": "F5"},
    }
    assert checks(rows[5]) == []


# --- Kelompok Pekerjaan: its items add up to its subtotal ----------------------


def subtotal(r: int, label: str, material=None, services=None) -> str:
    cells = [text(f"B{r}", label)]
    if material is not None:
        cells.append(number(f"G{r}", material))
    if services is not None:
        cells.append(number(f"H{r}", services))
    return row(r, *cells)


def test_a_kelompok_whose_items_do_not_add_up_to_its_subtotal_is_labelled(start):
    content = workbook(
        rab(
            line(4, "I", "PERSIAPAN"),
            line(
                5,
                "1",
                "Mobilisasi",
                "2",
                "ls",
                "1500000",
                "250000",
                "3000000",
                "500000",
            ),
            line(
                6,
                "2",
                "Direksi keet",
                "1",
                "ls",
                "1000000",
                "200000",
                "1000000",
                "200000",
            ),
            # 3.000.000 + 1.000.000 = 4.000.000; 500.000 + 200.000 = 700.000.
            subtotal(7, "Jumlah I", "4000000", "700000"),
            line(8, "II", "SIPIL"),
            line(9, "1", "Galian", "1", "m3", "2000000", "300000", "2000000", "300000"),
            line(10, "2", "Urugan", "2", "m3", "500000", "100000", "1000000", "200000"),
            # Material 2.000.000 + 1.000.000 = 3.000.000, but 2.000.000 is printed.
            subtotal(11, "Jumlah II", "2000000", "500000"),
            line(12, "III", "LAIN-LAIN"),
            line(
                13, "1", "Pembersihan", "1", "ls", "100000", "50000", "100000", "50000"
            ),
            # One figure for both: 100.000 + 50.000 = 150.000.
            subtotal(14, "Jumlah III", None, "150000"),
        )
    )
    client, _ = start(
        answer(
            (4, "GROUP", None),
            (5, "ITEM", 4),
            (6, "ITEM", 4),
            (7, "SUBTOTAL", 4),
            (8, "GROUP", None),
            (9, "ITEM", 8),
            (10, "ITEM", 8),
            (11, "SUBTOTAL", 8),
            (12, "GROUP", None),
            (13, "ITEM", 12),
            (14, "SUBTOTAL", 12, ("AMOUNT_COMBINED", "H14")),
        )
    )

    rows = rows_of(read(client, content))

    assert checks(rows[8]) == [
        {"code": "GROUP_TOTAL", "reason": "Total tidak sama dengan jumlah item"}
    ]
    assert [r for r, found in rows.items() if checks(found) and r != 8] == []
    assert rows[11]["material"] == value("2000000", "G11")


TOP_SUBTOTAL = {
    "code": "TOP_SUBTOTAL",
    "reason": "Subtotal tidak sama dengan jumlah Kelompok di atasnya",
}


def keterangan(r: int, description: str) -> str:
    return row(r, text(f"A{r}", "-"), text(f"B{r}", description))


def described_rab(*totals: str) -> bytes:
    """Two Kelompok, each Item Pekerjaan with a Keterangan under it: I sums
    to 1.000 + 2.000 = 3.000, with its subtotal; II to 2 x 1.000 + 1 x 2.000
    = 4.000, without one; together 7.000. Then `totals`, Material only, from
    row 15 down."""
    return workbook(
        rab(
            line(4, "I", "PERSIAPAN"),
            line(5, "1", "Mobilisasi", "1", "ls", "1000", None, "1000"),
            keterangan(6, "Termasuk demobilisasi"),
            line(7, "2", "Direksi keet", "1", "ls", "2000", None, "2000"),
            keterangan(8, "Ukuran 3 x 4 m"),
            subtotal(9, "Jumlah I", "3000"),
            line(10, "II", "SIPIL"),
            line(11, "1", "Galian", "2", "m3", "1000", None, "2000"),
            keterangan(12, "Kedalaman 1 m"),
            line(13, "2", "Urugan", "1", "m3", "2000", None, "2000"),
            keterangan(14, "Pasir urug"),
            *(
                subtotal(15 + offset, f"Total {offset}", figure)
                for offset, figure in enumerate(totals)
            ),
        )
    )


# The answer writes each Keterangan one level below its Item Pekerjaan, as
# asked, and the total rows after Kelompok II at the top level.
@pytest.mark.parametrize(
    "totals,kinds,labelled",
    [
        # Kelompok II's subtotal summed wrong in the file (4.500), then a grand
        # total summed from the items.
        (("4500", "7000"), ("SUBTOTAL", "TOTAL"), [15]),
        # The same after a total row that prints nothing.
        ((None, "4500", "7000"), ("SUBTOTAL", "SUBTOTAL", "TOTAL"), [16]),
        # The sum of the whole table, its PPN and the grand total.
        (("7000", "700", "7700"), ("SUBTOTAL",) * 3, []),
        # Kelompok II's own subtotal, then the sum of the whole table and PPN.
        (("4000", "7000", "700"), ("SUBTOTAL",) * 3, []),
    ],
    ids=[
        "kelompok subtotal summed wrong",
        "after a blank total",
        "whole table",
        "kelompok then whole",
    ],
)
def test_a_top_level_subtotal_that_is_not_its_kelompok_nor_the_whole_is_labelled(
    start, totals, kinds, labelled
):
    client, _ = start(
        answer(
            (4, "GROUP", None),
            (5, "ITEM", 4),
            (6, "DETAIL", 5),
            (7, "ITEM", 4),
            (8, "DETAIL", 7),
            (9, "SUBTOTAL", 4),
            (10, "GROUP", None),
            (11, "ITEM", 10),
            (12, "DETAIL", 11),
            (13, "ITEM", 10),
            (14, "DETAIL", 13),
            *((r, kind, None) for r, kind in enumerate(kinds, start=15)),
        )
    )

    response = read(client, described_rab(*totals))

    rows = rows_of(response)
    assert {r: checks(found) for r, found in rows.items() if checks(found)} == {
        r: [TOP_SUBTOTAL] for r in labelled
    }
    assert warnings_of(response) == []


def test_a_parent_with_its_own_figure_must_equal_its_priced_children(start):
    content = workbook(
        rab(
            line(4, "I", "PERSIAPAN"),
            # The Kelompok prints its own figures: 1.000.000 and 300.000.
            line(
                5, "1", "Pagar sementara", None, None, None, None, "1000000", "300000"
            ),
            # 10 x 60.000 = 600.000; 10 x 20.000 = 200.000.
            line(6, "a.", "Tiang", "10", "bh", "60000", "20000", "600000", "200000"),
            # 5 x 80.000 = 400.000; 5 x 20.000 = 100.000.
            # 600.000 + 400.000 = 1.000.000 as printed above, but Jasa
            # 200.000 + 100.000 = 300.000 too: the parent agrees.
            line(7, "b.", "Seng", "5", "lbr", "80000", "20000", "400000", "100000"),
            # 2 x 150.000 = 300.000; the parent prints 250.000.
            line(8, "2", "Papan nama", None, None, None, None, None, "250000"),
            line(9, "a.", "Rangka", "2", "bh", None, "150000", None, "300000"),
            # The child's Jumlah is negative, so it cannot be read: the sum is
            # not known, and the parent is neither compared nor missing a Volume.
            line(10, "3", "Pintu", None, None, None, None, "500000"),
            line(11, "a.", "Daun pintu", "1", "bh", None, None, "-5"),
        )
    )
    client, _ = start(
        answer(
            (4, "GROUP", None),
            (5, "ITEM", 4),
            (6, "ITEM", 5),
            (7, "ITEM", 5),
            (8, "ITEM", 4),
            (9, "ITEM", 8),
            (10, "ITEM", 4),
            (11, "ITEM", 10),
        )
    )

    rows = rows_of(read(client, content))

    assert (checks(rows[5]), checks(rows[10])) == ([], [])
    assert checks(rows[8]) == [
        {"code": "PARENT_TOTAL", "reason": "Harga induk ≠ jumlah anaknya"}
    ]
    assert rows[8]["services"] == value("250000", "H8")


def test_an_item_with_its_own_volume_is_summed_with_the_priced_rows_under_it(start):
    content = workbook(
        rab(
            line(4, "I", "PERPIPAAN"),
            # Material only: 240 x 100.000 = 24.000.000.
            line(5, "1", "Pipa baja", "240", "m'", "100000", None, "24000000"),
            # Jasa only, under item 1: 240 x 15.000 = 3.600.000, then another
            # volume and unit, 40 x 50.000 = 2.000.000.
            line(
                6, "-", "Pemasangan pipa", "240", "m'", None, "15000", None, "3600000"
            ),
            line(7, "-", "Pengelasan", "40", "titik", None, "50000", None, "2000000"),
            # No Satuan: 2 x 5.000.000 = 10.000.000 Material.
            line(8, "2", "Pompa", "2", None, "5000000", None, "10000000"),
            # 2 x 750.000 = 1.500.000 Jasa.
            line(
                9, "-", "Pemasangan pompa", "2", "unit", None, "750000", None, "1500000"
            ),
            # Material 24.000.000 + 10.000.000 = 34.000.000; Jasa 3.600.000 +
            # 2.000.000 + 1.500.000 = 7.100.000: every row, parents and the
            # rows under them.
            subtotal(10, "Jumlah I", "34000000", "7100000"),
            line(11, "", "TOTAL", None, None, None, None, "34000000", "7100000"),
        )
    )
    client, _ = start(
        answer(
            (4, "GROUP", None),
            (5, "ITEM", 4),
            (6, "ITEM", 5),
            (7, "ITEM", 5),
            (8, "ITEM", 4),
            (9, "ITEM", 8),
            (10, "SUBTOTAL", 4),
            (11, "TOTAL", None),
        )
    )

    response = read(client, content)

    rows = rows_of(response)
    assert warnings_of(response) == []
    # Not compared with the rows under it, and still an Item Pekerjaan that
    # needs its Satuan.
    assert {r: checks(found) for r, found in rows.items() if checks(found)} == {
        8: [{"code": "UNIT_MISSING", "reason": "Satuan tidak terbaca"}]
    }
    assert rows[5]["material"] == value("24000000", "G5")
    assert rows[5]["services"]["state"] == "BLANK"


def test_a_parent_that_prints_zero_is_summed_from_its_children(start):
    content = workbook(
        rab(
            # The Kelompok prints 0 on both sides, shown as "-" in the file.
            line(4, "I", "PERSIAPAN", None, None, None, None, "0", "0"),
            # 1 x 100.000 = 100.000 Material.
            line(5, "1", "Mobilisasi", "1", "ls", "100000", None, "100000"),
            # 2 x 25.000 = 50.000 Jasa.
            line(6, "2", "Papan nama", "2", "bh", None, "25000", None, "50000"),
            # 100.000 + 0 and 0 + 50.000: the sum of the items, not the 0 above.
            line(7, "", "TOTAL", None, None, None, None, "100000", "50000"),
        )
    )
    client, _ = start(
        answer(
            (4, "GROUP", None),
            (5, "ITEM", 4),
            (6, "ITEM", 4),
            (7, "TOTAL", None),
        )
    )

    response = read(client, content)

    assert warnings_of(response) == []
    assert all(checks(row) == [] for row in rows_of(response).values())


# --- the whole table: its Kelompok Pekerjaan add up to its total ------------------

TOTAL_WARNING = "Total akhir tidak sama dengan jumlah Kelompok Pekerjaan."


def warnings_of(response) -> list[str]:
    assert response.status_code == 200, response.text
    return response.json()["sheets"][0]["warnings"]


def priced_rab(*totals: str) -> bytes:
    return workbook(priced_sheet(*totals))


def priced_sheet(*totals: str) -> dict:
    """Kelompok I: 3.000.000 + 1.000.000 Material and 500.000 + 200.000 Jasa,
    with its subtotal 4.000.000 and 700.000 (4.700.000). Kelompok II, without a
    subtotal: 2.000.000 and 300.000 (2.300.000). Together 7.000.000. Then
    `totals`, one figure each in the Jasa column, from row 10 down."""
    return rab(
        line(4, "I", "PERSIAPAN"),
        line(5, "1", "Mobilisasi", "2", "ls", "1500000", "250000", "3000000", "500000"),
        line(
            6, "2", "Direksi keet", "1", "ls", "1000000", "200000", "1000000", "200000"
        ),
        subtotal(7, "Jumlah I", "4000000", "700000"),
        line(8, "II", "SIPIL"),
        line(9, "1", "Galian", "1", "m3", "2000000", "300000", "2000000", "300000"),
        *(
            subtotal(10 + offset, f"Total {offset}", None, figure)
            for offset, figure in enumerate(totals)
        ),
    )


def priced_answer(*totals: int, **top) -> dict:
    return answer(
        (4, "GROUP", None),
        (5, "ITEM", 4),
        (6, "ITEM", 4),
        (7, "SUBTOTAL", 4),
        (8, "GROUP", None),
        (9, "ITEM", 8),
        *((r, "TOTAL", None, ("AMOUNT_COMBINED", f"H{r}")) for r in totals),
        **top,
    )


@pytest.mark.parametrize(
    "jumlah,ppn,grand,warnings",
    [
        # JUMLAH 7.000.000, PPN 770.000, TOTAL 7.770.000: JUMLAH is the sum.
        ("7000000", "770000", "7770000", []),
        # 6.500.000, 715.000, 7.215.000: none of them is 7.000.000.
        ("6500000", "715000", "7215000", [TOTAL_WARNING]),
        # 6.500.000 is not 7.000.000; the two negative rows cannot be read and
        # are left out, the readable one is still compared.
        ("6500000", "-1", "-1", [TOTAL_WARNING]),
    ],
)
def test_a_total_that_is_not_the_sum_of_the_kelompok_warns_the_sheet(
    start, jumlah, ppn, grand, warnings
):
    client, _ = start(priced_answer(10, 11, 12))

    response = read(client, priced_rab(jumlah, ppn, grand))

    assert warnings_of(response) == warnings


EXTRA_TABLE = sheet(
    "Tambahan",
    row(1, text("A1", "Uraian"), text("B1", "Jumlah")),
    row(2, text("A2", "Pekerjaan tambah"), number("B2", "75000")),
)


def summed_answer() -> dict:
    """RAB (7.000.000, its JUMLAH 7.000.000) and Tambahan (75.000), summed up
    in REKAP."""
    both = priced_answer(10, summary_sheets=["REKAP"])
    both["tables"].append(
        {
            "sheet": "Tambahan",
            "header_rows": [1],
            "columns": [
                {"column": "A", "role": "DESCRIPTION"},
                {"column": "B", "role": "AMOUNT_COMBINED"},
            ],
            "rows": "2 I0",
        }
    )
    return both


REKAP_WARNING = "Total tidak sama dengan sheet REKAP."


# RAB: Material 3.000.000 + 1.000.000 + 2.000.000 = 6.000.000, Jasa 500.000 +
# 200.000 + 300.000 = 1.000.000, together 7.000.000. Tambahan: 75.000.
@pytest.mark.parametrize(
    "rekap,warned",
    [
        # Each table's total, and both together: 7.000.000 + 75.000 = 7.075.000.
        (
            [number("B1", "7000000"), number("C1", "75000"), number("D1", "7075000")],
            (False, False),
        ),
        # Each table's total, not both together.
        ([number("B1", "7000000"), number("C1", "75000")], (False, False)),
        # Only both together, written as text.
        ([text("B1", "Rp 7.075.000")], (False, False)),
        # RAB's Material and Jasa apart, with no total of the two.
        (
            [number("B1", "6000000"), number("C1", "1000000"), number("D1", "75000")],
            (False, False),
        ),
        # RAB's Jasa is 1.100.000 here, not 1.000.000; Tambahan's 75.000 is there.
        (
            [number("B1", "6000000"), number("C1", "1100000"), number("D1", "75000")],
            (True, False),
        ),
        # RAB apart, Tambahan nowhere, and no 7.075.000 for both.
        ([number("B1", "6000000"), number("C1", "1000000")], (False, True)),
        # 7.100.000 is neither table, nor both.
        ([number("B1", "7100000")], (True, True)),
        # A formula without a stored result: nothing to compare with.
        ([number("B1", None, formula="RAB!H10+Tambahan!B2")], (False, False)),
    ],
    ids=[
        "each and both",
        "each",
        "both as text",
        "material and jasa apart",
        "jasa apart is wrong",
        "one table missing",
        "neither",
        "not computed",
    ],
)
def test_a_total_that_is_not_in_the_summary_sheet_warns_the_sheet(start, rekap, warned):
    client, _ = start(summed_answer())
    summary = sheet("REKAP", row(1, text("A1", "TOTAL"), *rekap))

    response = read(client, workbook(summary, priced_sheet("7000000"), EXTRA_TABLE))

    assert response.status_code == 200, response.text
    assert [table["warnings"] for table in response.json()["sheets"]] == [
        [REKAP_WARNING] if table_warned else [] for table_warned in warned
    ]


# --- completeness ---------------------------------------------------------------


def test_a_priced_item_without_its_volume_or_unit_is_labelled(start):
    content = workbook(
        rab(
            line(4, "I", "PERSIAPAN"),
            # Priced, but no Volume and no Satuan.
            line(5, "1", "Mobilisasi", None, None, None, None, "3000000"),
            # Priced, with a Volume that is not one number and no Satuan.
            row(
                6,
                text("A6", "2"),
                text("B6", "Galian"),
                text("C6", "± 2"),
                number("E6", "50000"),
                number("G6", "100000"),
            ),
            # Not priced: nothing is missing.
            line(7, "3", "Urugan"),
        )
    )
    client, _ = start(
        answer((4, "GROUP", None), (5, "ITEM", 4), (6, "ITEM", 4), (7, "ITEM", 4))
    )
    rows = rows_of(read(client, content))

    missing = [
        {"code": "VOLUME_MISSING", "reason": "Volume tidak terbaca"},
        {"code": "UNIT_MISSING", "reason": "Satuan tidak terbaca"},
    ]
    assert checks(rows[5]) == missing
    assert checks(rows[6]) == missing
    assert checks(rows[7]) == []


def test_a_harga_gabungan_item_priced_by_its_unit_price_only_is_checked_too(start):
    content = workbook(
        sheet(
            "Rincian",
            COMBINED_HEADER,
            combined_line(4, "A", "PEKERJAAN SIPIL"),
            # Only a Harga: no Qty, no Satuan, no Total.
            combined_line(5, "1", "Bongkar paving", None, None, "50000"),
            row(
                6,
                text("A6", "2"),
                text("B6", "Pasang paving"),
                number("C6", "4"),
                text("D6", "m2"),
                number("E6", "12500"),
                hidden=True,
            ),
        )
    )
    client, _ = start(
        answer(
            (4, "GROUP", None),
            (5, "ITEM", 4),
            (6, "ITEM", 4),
            columns=COMBINED_COLUMNS[:5],
            sheet_name="Rincian",
            document_kind="VENDOR_BID",
        )
    )

    rows = rows_of(read(client, content, role="VENDOR_BID"))

    assert checks(rows[5]) == [
        {"code": "VOLUME_MISSING", "reason": "Volume tidak terbaca"},
        {"code": "UNIT_MISSING", "reason": "Satuan tidak terbaca"},
    ]
    assert checks(rows[6]) == [{"code": "HIDDEN_ROW", "reason": "Baris tersembunyi"}]


def test_a_priced_row_the_tree_leaves_out_warns_the_sheet(start):
    content = workbook(
        rab(
            line(4, "I", "PERSIAPAN"),
            line(5, "1", "Mobilisasi", "1", "ls", "100000", None, "100000"),
            # Priced, but left out of the answer.
            line(6, "2", "Direksi keet", "1", "ls", "200000", None, "200000"),
            line(7, "3", "Papan nama", "1", "bh", "150000", None, "150000"),
            # Zero is no price.
            line(8, "", "", None, None, None, None, "0"),
            line(9, "4", "Pembersihan", "1", "ls", "50000", None, "50000"),
            # Below the last answered row: still a price outside the tree.
            line(11, "", "Lampiran harga", None, None, "75000"),
        )
    )
    client, _ = start(
        answer(
            (4, "GROUP", None),
            (5, "ITEM", 4),
            (9, "ITEM", 4),
        )
    )

    response = read(client, content)

    assert warnings_of(response) == ["Baris berharga di luar uraian: 6, 7, 11."]


def test_notes_below_the_table_or_with_no_text_are_left_out(start):
    content = workbook(
        rab(
            line(4, "I", "PERSIAPAN"),
            line(5, "1", "Mobilisasi", "1", "ls", "100000", None, "100000"),
            # A note inside the table, with its text: kept.
            line(6, "", "Catatan: harga termasuk PPN"),
            # A note inside the table with no text under Uraian: nothing to show.
            row(7, text("F7", "lihat lampiran")),
            line(8, "2", "Papan nama", "1", "bh", "50000", None, "50000"),
            # Below the table: the terbilang, then a signature under the price
            # columns.
            line(9, "", "Terbilang : Seratus lima puluh ribu rupiah"),
            # A date kept as a number under Jumlah Jasa is no price.
            row(10, text("F10", "Direktur"), number("H10", "46356", style=3)),
            # Answered as a note below the table, but it prints a price.
            line(11, "", "Biaya tambahan", None, None, None, None, "75000"),
        ),
        styles=STYLES,
    )
    client, _ = start(
        answer(
            (4, "GROUP", None),
            (5, "ITEM", 4),
            (6, "NOTE", None),
            (7, "NOTE", None),
            (8, "ITEM", 4),
            (9, "NOTE", None),
            (10, "NOTE", None),
            (11, "NOTE", None),
        )
    )

    response = read(client, content)

    assert list(rows_of(response)) == [4, 5, 6, 8]
    assert warnings_of(response) == ["Baris berharga di luar uraian: 11."]


def test_a_table_answered_with_notes_only_is_no_table(start):
    content = workbook(
        rab(line(4, "I", "PERSIAPAN")),
        sheet("Catatan", HEADER, row(4, text("B4", "Harga sudah termasuk PPN"))),
    )
    data = answer((4, "GROUP", None))
    data["tables"].append(
        {"sheet": "Catatan", "header_rows": [3], "columns": COLUMNS, "rows": "4 N0"}
    )
    client, _ = start(data)

    response = read(client, content)

    assert response.status_code == 200, response.text
    assert [table["id"] for table in response.json()["sheets"]] == ["RAB"]


# --- structure ---------------------------------------------------------------------

NUMBER_ORDER = {"code": "NUMBER_ORDER", "reason": "Nomor tidak berurutan"}


def misnumbered(rows: dict) -> list[int]:
    return [r for r, found in rows.items() if NUMBER_ORDER in checks(found)]


def test_a_number_that_does_not_follow_the_one_before_it_is_labelled(start):
    content = workbook(
        rab(
            line(4, "I", "PERSIAPAN"),
            line(5, "1", "Mobilisasi"),
            line(6, "2", "Direksi keet"),
            # 3 is missing.
            line(7, "4", "Papan nama"),
            line(8, "II", "SIPIL"),
            # Numbered on from Kelompok I: the first under II is not 1.
            line(9, "5.", "Galian"),
            line(10, "a", "Galian tanah"),
            line(11, "b", "Galian batu"),
            line(12, "-", "Termasuk buang"),
            # c comes before d; a dash or no number is never in order.
            line(13, "d", "Galian lumpur"),
            line(14, "6", "Urugan"),
            line(15, "", "Pemadatan"),
            line(16, "IV", "LAIN-LAIN"),
            line(17, "1.1", "Pembersihan"),
            line(18, "1.2", "Pengukuran"),
            line(19, "1.2", "Dokumentasi"),
        )
    )
    client, _ = start(
        answer(
            (4, "GROUP", None),
            (5, "ITEM", 4),
            (6, "ITEM", 4),
            (7, "ITEM", 4),
            (8, "GROUP", None),
            (9, "GROUP", 8),
            (10, "ITEM", 9),
            (11, "ITEM", 9),
            (12, "DETAIL", 11),
            (13, "ITEM", 9),
            (14, "ITEM", 8),
            (15, "ITEM", 8),
            (16, "GROUP", None),
            (17, "ITEM", 16),
            (18, "ITEM", 16),
            (19, "ITEM", 16),
        )
    )

    rows = rows_of(read(client, content))

    # 4 after 2, 5 first under II, d after b, IV after II, 1.2 after 1.2.
    assert misnumbered(rows) == [7, 9, 13, 16, 19]


@pytest.mark.parametrize(
    ("numbered", "labelled"),
    [
        # (row, number, kind, parent row)
        pytest.param(
            # The table's first Kelompok Pekerjaan is 2: 1 is missing.
            [
                (4, "2", "GROUP", None),
                (5, "1", "ITEM", 4),
                (6, "3", "GROUP", None),
                (7, "1", "ITEM", 6),
            ],
            4,
            id="kelompok-2",
        ),
        pytest.param(
            [
                (4, "II", "GROUP", None),
                (5, "1", "ITEM", 4),
                (6, "III", "GROUP", None),
                (7, "1", "ITEM", 6),
            ],
            4,
            id="kelompok-II",
        ),
        pytest.param(
            # Under 4, its first item is 4.3: 4.1 and 4.2 are missing.
            [
                (4, "1", "GROUP", None),
                (5, "2", "GROUP", None),
                (6, "3", "GROUP", None),
                (7, "4", "GROUP", None),
                (8, "4.3", "ITEM", 7),
                (9, "4.4", "ITEM", 7),
            ],
            8,
            id="item-4.3-under-4",
        ),
        pytest.param(
            # A dash is no number: 2 is the first under I.
            [
                (4, "I", "GROUP", None),
                (5, "-", "DETAIL", 4),
                (6, "2", "ITEM", 4),
                (7, "3", "ITEM", 4),
            ],
            6,
            id="dash-then-2",
        ),
    ],
)
def test_a_first_number_that_is_not_the_first_of_its_numbering_is_labelled(
    start, numbered, labelled
):
    content = workbook(rab(*(line(r, no, "Uraian") for r, no, _, _ in numbered)))
    client, _ = start(answer(*((r, kind, parent) for r, _, kind, parent in numbered)))

    rows = rows_of(read(client, content))

    assert misnumbered(rows) == [labelled]


def test_numberings_that_start_at_their_first_are_not_labelled(start):
    content = workbook(
        rab(
            line(4, "A", "PERSIAPAN"),
            line(5, "-", "Termasuk perizinan"),
            line(6, "1", "Mobilisasi"),
            line(7, "a", "Alat"),
            line(8, "b", "Tenaga"),
            line(9, "2", "Direksi keet"),
            # i alone is roman, not the ninth letter.
            line(10, "i", "Rangka"),
            line(11, "B", "SIPIL"),
            line(12, "1", "Galian"),
            line(13, "1.1", "Galian tanah"),
            line(14, "1.2", "Galian batu"),
            line(15, "2", "Urugan"),
            line(16, "C", "LAIN-LAIN"),
            # I alone is roman, not the ninth letter.
            line(17, "I", "Pembersihan"),
        )
    )
    client, _ = start(
        answer(
            (4, "GROUP", None),
            (5, "DETAIL", 4),
            (6, "ITEM", 4),
            (7, "ITEM", 6),
            (8, "ITEM", 6),
            (9, "ITEM", 4),
            (10, "ITEM", 9),
            (11, "GROUP", None),
            (12, "GROUP", 11),
            (13, "ITEM", 12),
            (14, "ITEM", 12),
            (15, "ITEM", 11),
            (16, "GROUP", None),
            (17, "ITEM", 16),
        )
    )

    rows = rows_of(read(client, content))

    assert misnumbered(rows) == []


def test_only_the_first_number_under_a_parent_must_be_the_first(start):
    content = workbook(
        rab(
            line(4, "I", "SIPIL"),
            line(5, "1", "Galian"),
            line(6, "2", "Urugan"),
            # A letter among numbers under I, but not the first number there.
            line(7, "b", "Pemadatan"),
            line(8, "3", "Pembersihan"),
        )
    )
    client, _ = start(
        answer(
            (4, "GROUP", None),
            (5, "ITEM", 4),
            (6, "ITEM", 4),
            (7, "ITEM", 4),
            (8, "ITEM", 4),
        )
    )

    rows = rows_of(read(client, content))

    assert misnumbered(rows) == []


def test_a_hidden_row_with_a_price_is_labelled_and_still_counted(start):
    content = workbook(
        rab(
            line(4, "I", "PERSIAPAN"),
            line(5, "1", "Mobilisasi", "1", "ls", "100000", None, "100000"),
            line(
                6, "2", "Direksi keet", "1", "ls", "200000", None, "200000", hidden=True
            ),
            line(7, "-", "Termasuk listrik", hidden=True),
            # 100.000 + 200.000 = 300.000: the hidden item is in the sum.
            subtotal(8, "Jumlah I", "300000"),
        )
    )
    client, _ = start(
        answer(
            (4, "GROUP", None),
            (5, "ITEM", 4),
            (6, "ITEM", 4),
            (7, "DETAIL", 6),
            (8, "SUBTOTAL", 4),
        )
    )

    rows = rows_of(read(client, content))

    assert checks(rows[6]) == [{"code": "HIDDEN_ROW", "reason": "Baris tersembunyi"}]
    assert [r for r, found in rows.items() if checks(found)] == [6]


# --- the sheet --------------------------------------------------------------------

SEEMS_BID = "Berkas ini tampak seperti Rincian Penawaran, bukan OE."
SEEMS_OE = "Berkas ini tampak seperti OE, bukan Rincian Penawaran."
GROUPS = "Berkas memuat lebih dari satu Kelompok Harga. Pastikan kelompok yang dipakai."


@pytest.mark.parametrize(
    "role,kind,groups,warnings",
    [
        ("OE", "OE", 1, []),
        ("OE", "VENDOR_BID", 1, [SEEMS_BID]),
        ("VENDOR_BID", "OE", 1, [SEEMS_OE]),
        # Not put anywhere yet: nothing to disagree with.
        (None, "VENDOR_BID", 1, []),
        ("VENDOR_BID", "VENDOR_BID", 2, [GROUPS]),
        ("OE", "VENDOR_BID", 3, [SEEMS_BID, GROUPS]),
    ],
)
def test_a_file_unlike_its_place_or_with_several_price_groups_warns_the_sheet(
    start, role, kind, groups, warnings
):
    client, _ = start(ANSWER | {"document_kind": kind, "price_groups": groups})

    response = read(client, workbook(RAB), role=role)

    assert warnings_of(response) == warnings


def test_a_warning_names_at_most_ten_left_out_rows(start):
    # Rows 5 to 16 are priced and left out: twelve rows, ten named.
    priced = [line(r, str(r), f"Item {r}", "1", "ls", "1000") for r in range(5, 17)]
    content = workbook(
        rab(line(4, "I", "PERSIAPAN"), *priced, line(17, "1", "Akhir", "1", "ls"))
    )
    client, _ = start(
        answer(
            (4, "GROUP", None),
            (17, "ITEM", 4),
        )
    )

    response = read(client, content)

    assert warnings_of(response) == [
        "Baris berharga di luar uraian: 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, …."
    ]


# --- the upload takes a reading as it came -------------------------------------


def test_a_checked_reading_is_uploaded_and_kept_with_its_labels(start):
    content = workbook(
        rab(
            line(4, "I", "PERSIAPAN"),
            # No Harga Satuan: 1.000.000 / 4 = 250.000, derived.
            line(5, "1", "Urugan", "4", "m3", None, None, "1000000"),
            # Priced without a Volume or Satuan: two labels.
            line(6, "2", "Biaya K3", None, None, None, None, "500000"),
        )
    )
    client, _ = start(
        answer(
            (4, "GROUP", None), (5, "ITEM", 4), (6, "ITEM", 4), columns=AMOUNT_COLUMNS
        )
    )
    (table,) = read(client, content).json()["sheets"]
    procurement = client.post("/api/procurements", json=PROCUREMENT).json()

    uploaded = client.post(
        f"/api/procurements/{procurement['id']}/spreadsheets",
        json={
            "role": "OE",
            "filename": "OE Fiktif.xlsx",
            "content": base64.b64encode(content).decode("ascii"),
            "sheet": table,
        },
    )

    assert uploaded.status_code == 201, uploaded.text
    kept = client.get(
        f"/api/procurements/{procurement['id']}/documents/{uploaded.json()['id']}"
        "/spreadsheet"
    ).json()["candidate"]
    rows = {line["sourceRow"]: line for line in kept["rows"]}
    assert rows[5]["unitPrice"]["material"] == derived("250000", "G5")
    assert checks(rows[6]) == [
        {"code": "VOLUME_MISSING", "reason": "Volume tidak terbaca"},
        {"code": "UNIT_MISSING", "reason": "Satuan tidak terbaca"},
    ]
