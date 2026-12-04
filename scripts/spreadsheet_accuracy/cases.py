"""The synthetic accuracy set: 27 invented OE and Rincian Penawaran workbooks
with their answer keys.

They look like the procurement workbooks PRISM reads (kop, two-row headings,
Bab I–V, SUBTOTAL and TOTAL, Rekapitulasi, terbilang and signatures), but
every name, work line and figure is invented. The owner is the neutral
"PT CONTOH ENERGI NIAGA"; Vendors are "Contoh" companies. Most files are short
(at most 100 table rows); three are long. Each varies one or two things a
reader can trip on.
"""

import random
from collections.abc import Callable, Sequence
from dataclasses import replace
from decimal import Decimal

from . import xlsx
from .book import Case, Columns, Detail, Label, rupiah_text

OWNER = "PT CONTOH ENERGI NIAGA"
PILOT = ("oe-02-rekap.xlsx", "oe-03-judul-inggris.xlsx", "rp-02-urutan-lain.xlsx")

# --- invented work lines -------------------------------------------------------

# (description, volume, unit, unit price Material, unit price Jasa)
Line = tuple[str, Decimal | int | str, str, int | str | None, int | str | None]

PERSIAPAN: tuple[str, list[Line]] = (
    "PEKERJAAN PERSIAPAN",
    [
        ("Mobilisasi dan demobilisasi peralatan kerja", 1, "ls", None, 8_750_000),
        ("Pembuatan direksi keet dan gudang sementara", 1, "ls", 3_250_000, 2_400_000),
        ("Pengukuran dan pemasangan bouwplank", 120, "m'", 18_500, 9_750),
        ("Penyediaan air kerja dan listrik kerja", 1, "ls", 1_850_000, 950_000),
        ("Papan nama pekerjaan", 1, "bh", 650_000, 225_000),
    ],
)
SIPIL: tuple[str, list[Line]] = (
    "PEKERJAAN SIPIL",
    [
        ("Galian tanah biasa kedalaman sampai 1 m", "86.5", "m3", None, 92_500),
        ("Urugan pasir bawah pondasi tebal 5 cm", "4.25", "m3", 315_000, 64_000),
        ("Beton mutu fc' 20 MPa untuk pondasi pompa", "12.8", "m3", 1_245_000, 385_000),
        ("Pembesian dengan besi ulir", 1_150, "kg", 14_850, 3_900),
        ("Bekisting kayu untuk pondasi", 36, "m2", 118_000, 72_500),
        ("Pasangan bata ringan tebal 10 cm", 64, "m2", 132_500, 58_000),
        ("Plesteran dan acian dinding", 128, "m2", 38_750, 41_500),
    ],
)
MEKANIKAL: tuple[str, list[Line]] = (
    "PEKERJAAN MEKANIKAL",
    [
        ("Pipa baja karbon 4 inci sch 40", 72, "m'", 1_385_000, 215_000),
        ("Elbow 90 derajat 4 inci", 14, "bh", 425_000, 85_000),
        ("Gate valve 4 inci kelas 150", 6, "bh", 7_850_000, 650_000),
        ("Flange weld neck 4 inci", 24, "bh", 535_000, 72_500),
        ("Gasket spiral wound 4 inci", 24, "bh", 185_000, 15_000),
        ("Uji tekan hidrostatik jalur pipa", 1, "ls", 2_250_000, 6_400_000),
    ],
)
LISTRIK: tuple[str, list[Line]] = (
    "PEKERJAAN LISTRIK",
    [
        ("Kabel NYY 4 x 16 mm2", 145, "m'", 285_000, 22_500),
        ("Panel distribusi 400 A lengkap", 1, "unit", 68_500_000, 4_750_000),
        ("Lampu penerangan LED 100 W tahan ledak", 18, "titik", 4_650_000, 375_000),
        ("Grounding dengan batang tembaga", 4, "titik", 1_950_000, 650_000),
        ("Kabel tray galvanis 300 mm", 60, "m'", 425_000, 85_000),
    ],
)
PENGECATAN: tuple[str, list[Line]] = (
    "PEKERJAAN PENGECATAN",
    [
        ("Pembersihan permukaan sand blasting Sa 2,5", 640, "m2", 42_500, 68_000),
        ("Cat dasar zinc rich epoxy 75 mikron", 640, "m2", 58_000, 21_500),
        ("Cat antara epoxy 125 mikron", 640, "m2", 64_500, 21_500),
        ("Cat akhir polyurethane 50 mikron", 640, "m2", 71_250, 21_500),
    ],
)
K3: tuple[str, list[Line]] = (
    "PEKERJAAN K3 DAN LINGKUNGAN",
    [
        ("Alat pelindung diri pekerja", 24, "set", 1_250_000, None),
        ("Rambu K3 dan barikade", 1, "ls", 3_850_000, 650_000),
        ("Pembersihan lokasi dan pembuangan puing", 1, "ls", None, 4_250_000),
    ],
)
# Keterangan Pekerjaan lines written under an item, by its description.
DETAILS = {
    "Pipa baja karbon 4 inci sch 40": ["Spesifikasi ASTM A106 Gr. B, seamless"],
    "Gate valve 4 inci kelas 150": ["Merk setara, lengkap dengan baut dan mur"],
    "Panel distribusi 400 A lengkap": [
        "Termasuk MCCB, busbar tembaga dan lampu indikator",
        "Uji fungsi disaksikan pengawas",
    ],
    "Beton mutu fc' 20 MPa untuk pondasi pompa": ["Termasuk uji slump dan kubus"],
    "Cat akhir polyurethane 50 mikron": ["Warna sesuai standar perusahaan"],
}

ROMAN = ["I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X"]
_UNITS = (
    "nol satu dua tiga empat lima enam tujuh delapan sembilan sepuluh sebelas"
).split()


def terbilang(value: Decimal) -> str:
    """A whole Rupiah amount in Indonesian words, as printed under a table."""

    def words(n: int) -> str:
        if n < 12:
            return _UNITS[n]
        if n < 20:
            return f"{_UNITS[n - 10]} belas"
        if n < 100:
            rest = n % 10
            return f"{_UNITS[n // 10]} puluh" + (f" {_UNITS[rest]}" if rest else "")
        for size, name in (
            (10**9, "miliar"),
            (10**6, "juta"),
            (1000, "ribu"),
            (100, "ratus"),
        ):
            if n >= size:
                head, rest = divmod(n, size)
                if size == 100:
                    first = "seratus" if head == 1 else f"{words(head)} ratus"
                elif size == 1000 and head == 1:
                    first = "seribu"
                else:
                    first = f"{words(head)} {name}"
                return first + (f" {words(rest)}" if rest else "")
        raise ValueError(n)

    whole = int(value)
    return f"Terbilang : {words(whole).capitalize()} rupiah"


# --- kop, headings and signatures ---------------------------------------------


def kop_oe(sheet: xlsx.Sheet, job: str, title: str = "OWNER ESTIMATE (OE)") -> None:
    sheet.text("A1", OWNER, xlsx.BOLD)
    sheet.text("A2", title, xlsx.BOLD)
    sheet.text("A4", "Pekerjaan")
    sheet.text("C4", f": {job}")
    sheet.text("A5", "Lokasi")
    sheet.text("C5", ": Terminal BBM Contoh Utara")


def kop_vendor(sheet: xlsx.Sheet, vendor: str, job: str) -> None:
    sheet.text("A1", vendor, xlsx.BOLD)
    sheet.text("A2", "Jl. Contoh Raya No. 17, Kota Contoh")
    sheet.text("A4", "RINCIAN PENAWARAN HARGA", xlsx.BOLD)
    sheet.text("A5", f"Pekerjaan : {job}")
    sheet.text("A6", f"Kepada : {OWNER}")


def heading(sheet: xlsx.Sheet, row: int, cells: dict[str, str]) -> None:
    for column, text in cells.items():
        sheet.text(f"{column}{row}", text, xlsx.BOLD)


def standard_heading(sheet: xlsx.Sheet, top: int, *, depth_columns: str = "BD") -> None:
    """NO. | URAIAN PEKERJAAN | VOLUME | SAT. | HARGA SATUAN (MATERIAL, JASA) |
    JUMLAH HARGA (MATERIAL, JASA), over two rows, in A to J."""
    first, last = depth_columns[0], depth_columns[-1]
    sub = top + 1
    heading(
        sheet,
        top,
        {
            "A": "NO.",
            first: "URAIAN PEKERJAAN",
            "E": "VOLUME",
            "F": "SAT.",
            "G": "HARGA SATUAN",
            "I": "JUMLAH HARGA",
        },
    )
    heading(sheet, sub, {"G": "MATERIAL", "H": "JASA", "I": "MATERIAL", "J": "JASA"})
    for cells in (f"A{top}:A{sub}", f"{first}{top}:{last}{sub}", f"E{top}:E{sub}"):
        sheet.merge(cells)
    for cells in (f"F{top}:F{sub}", f"G{top}:H{top}", f"I{top}:J{top}"):
        sheet.merge(cells)
    for column, width in zip(
        "ABCDEFGHIJ", (7, 3, 3, 50, 9, 7, 15, 15, 18, 18), strict=True
    ):
        sheet.width(column, width)


STANDARD = Columns(
    number="A",
    description=("B", "C", "D"),
    volume="E",
    unit="F",
    price_material="G",
    price_services="H",
    amount_material="I",
    amount_services="J",
)
SIMPLE = Columns(
    number="A",
    description=("B",),
    volume="C",
    unit="D",
    price_material="E",
    price_services="F",
    amount_material="G",
    amount_services="H",
)


def simple_heading(sheet: xlsx.Sheet, top: int, names: dict[str, str]) -> None:
    heading(sheet, top, names)
    for column, width in zip(
        "ABCDEFGHIJ", (6, 52, 9, 8, 15, 15, 18, 18, 18, 18), strict=True
    ):
        sheet.width(column, width)


def sign_oe(detail: Detail, total: Decimal, column: str | None = None) -> None:
    detail.note(terbilang(total), column)
    detail.skip()
    detail.note("Kota Contoh, 18 November 2026", column)
    detail.note("Disusun oleh,", column)
    detail.skip(3)
    detail.note("Ratna Prameswari Contoh", column)
    detail.note("Perencana Teknik", column)


def sign_vendor(detail: Detail, vendor: str, total: Decimal) -> None:
    detail.note(terbilang(total))
    detail.skip()
    detail.note("Kota Contoh, 20 November 2026")
    detail.note(vendor)
    detail.note("Meterai")
    detail.skip(2)
    detail.note("Bagus Hartanto Contoh")
    detail.note("Direktur")


def total_of(detail: Detail, row: int) -> Decimal:
    figures = detail.rows_by_row[row].figures
    return sum(
        (
            v
            for k, v in figures.items()
            if k in ("material", "services", "combined") and v
        ),
        Decimal(0),
    )


# --- writing sections ------------------------------------------------------------

Numbering = Callable[[int, int], tuple[str | None, str | None]]


def roman(group: int, item: int) -> tuple[str | None, str | None]:
    return ROMAN[group], str(item + 1)


def dotted(group: int, item: int) -> tuple[str | None, str | None]:
    return str(group + 1), f"{group + 1}.{item + 1}"


def lettered(group: int, item: int) -> tuple[str | None, str | None]:
    return chr(65 + group), str(item + 1)


def unnumbered(group: int, item: int) -> tuple[str | None, str | None]:
    return None, None


def sections(
    detail: Detail,
    groups: list[tuple[str, list[Line]]],
    *,
    numbering: Numbering = roman,
    subtotal: str | None = "SUBTOTAL",
    details: bool = False,
    subtotal_column: str | None = None,
) -> list[int]:
    """Writes each group with its items (and their Keterangan Pekerjaan lines),
    closed by a SUBTOTAL. Returns the SUBTOTAL rows, or the item rows when no
    SUBTOTAL is written."""
    sums = []
    for g, (title, lines) in enumerate(groups):
        group_number, _ = numbering(g, 0)
        group = detail.group(title, group_number)
        items = []
        for i, (text, volume, unit, material, services) in enumerate(lines):
            _, number = numbering(g, i)
            items.append(
                detail.item(text, volume, unit, material, services, number=number)
            )
            if details:
                for line in DETAILS.get(text, []):
                    detail.detail(line)
        if subtotal is None:
            sums.extend(items)
        else:
            label = f"{subtotal} {group_number}" if group_number else subtotal
            sums.append(detail.subtotal(label, group, text_column=subtotal_column))
    return sums


def summary(
    sheet: xlsx.Sheet,
    detail: Detail,
    top: int,
    groups: Sequence[tuple[str | None, str, int]],
    *,
    written: dict[int, dict[str, Decimal]] | None = None,
) -> None:
    """A Rekapitulasi: each Bab's Jumlah Harga Material and Jasa taken from the
    detail sheet's SUBTOTAL row, their JUMLAH, and the TOTAL of each column.
    `written` types other figures on the Bab at that index."""
    heading(
        sheet,
        top,
        {
            "A": "NO.",
            "B": "URAIAN PEKERJAAN",
            "C": "MATERIAL",
            "D": "JASA",
            "E": "JUMLAH",
        },
    )
    sheet.width("B", 46)
    for column in "CDE":
        sheet.width(column, 18)
    source = detail.sheet.name
    columns = detail.columns
    totals = {"material": Decimal(0), "services": Decimal(0)}
    row = top + 1
    for index, (number, title, subtotal_row) in enumerate(groups):
        if number:
            sheet.text(f"A{row}", number)
        sheet.text(f"B{row}", title)
        figures = detail.rows_by_row[subtotal_row].figures
        for side, column in (("material", "C"), ("services", "D")):
            value = figures.get(side) or Decimal(0)
            typed = (written or {}).get(index, {}).get(side)
            amount_column = getattr(columns, f"amount_{side}")
            if typed is not None:
                sheet.number(f"{column}{row}", typed, xlsx.MONEY)
            else:
                sheet.number(
                    f"{column}{row}",
                    value,
                    xlsx.MONEY,
                    f"'{source}'!{amount_column}{subtotal_row}",
                )
            totals[side] += typed if typed is not None else value
        both = sum(
            (
                (written or {}).get(index, {}).get(side) or figures.get(side) or 0
                for side in ("material", "services")
            ),
            Decimal(0),
        )
        sheet.number(f"E{row}", both, xlsx.MONEY, f"C{row}+D{row}")
        row += 1
    sheet.text(f"B{row}", "TOTAL", xlsx.BOLD)
    for side, column in (("material", "C"), ("services", "D")):
        sheet.number(
            f"{column}{row}",
            totals[side],
            xlsx.MONEY,
            f"SUM({column}{top + 1}:{column}{row - 1})",
        )
    sheet.number(
        f"E{row}", totals["material"] + totals["services"], xlsx.MONEY, f"C{row}+D{row}"
    )


def case(
    name: str,
    about: str,
    sheets: list[xlsx.Sheet],
    details: list[Detail],
    *,
    kind: str,
    role: str | None,
    summary_sheets: tuple[str, ...] = (),
    labels: tuple[Label, ...] = (),
    swap_risk: bool = False,
    pair: str | None = None,
) -> Case:
    return Case(
        name=name,
        about=about,
        content=xlsx.workbook(*sheets),
        document_kind=kind,
        role=role,
        tables=tuple(detail.table() for detail in details),
        summary_sheets=summary_sheets,
        labels=tuple(label for detail in details for label in detail.labels) + labels,
        swap_risk=swap_risk,
        pair=pair,
    )


# --- the OE files ------------------------------------------------------------------


def oe_dasar() -> Case:
    sheet = xlsx.Sheet("Rincian OE")
    kop_oe(sheet, "Perbaikan Rumah Pompa Transfer")
    standard_heading(sheet, 8)
    detail = Detail(sheet, STANDARD, 10, header_rows=(8, 9))
    bab = detail.group("PEKERJAAN PERSIAPAN", "I")
    for i, line in enumerate(PERSIAPAN[1][:3]):
        detail.item(*line, number=str(i + 1))
    sub1 = detail.subtotal("SUBTOTAL BAB I", bab)
    bab = detail.group("PEKERJAAN SIPIL DAN MEKANIKAL", "II")
    detail.group("Pekerjaan Sipil", "A", depth=1)
    for i, line in enumerate(SIPIL[1][:4]):
        detail.item(*line, number=str(i + 1))
    detail.group("Pekerjaan Mekanikal", "B", depth=1)
    for i, line in enumerate(MEKANIKAL[1][:4]):
        detail.item(*line, number=str(i + 1))
    sub2 = detail.subtotal("SUBTOTAL BAB II", bab)
    bab = detail.group("PEKERJAAN K3 DAN LINGKUNGAN", "III")
    for i, line in enumerate(K3[1]):
        detail.item(*line, number=str(i + 1))
    sub3 = detail.subtotal("SUBTOTAL BAB III", bab)
    total = detail.total("TOTAL", [sub1, sub2, sub3])
    detail.skip()
    sign_oe(detail, total_of(detail, total), "D")
    return case(
        "oe-01-dasar.xlsx",
        "OE dasar: kop, judul dua baris, Bab dan sub-kelompok, uraian bertingkat B/C/D",
        [sheet],
        [detail],
        kind="OE",
        role="OE",
    )


def oe_rekap() -> Case:
    rekap = xlsx.Sheet("REKAP")
    kop_oe(rekap, "Penggantian Jalur Pipa Transfer", "REKAPITULASI OWNER ESTIMATE")
    sheet = xlsx.Sheet("RINCIAN OE")
    kop_oe(sheet, "Penggantian Jalur Pipa Transfer")
    simple_heading(
        sheet,
        7,
        {
            "A": "NO",
            "B": "URAIAN PEKERJAAN",
            "C": "VOLUME",
            "D": "SATUAN",
            "E": "HARGA SATUAN MATERIAL",
            "F": "HARGA SATUAN JASA",
            "G": "JUMLAH MATERIAL",
            "H": "JUMLAH JASA",
        },
    )
    detail = Detail(sheet, SIMPLE, 8, header_rows=(7,))
    groups = [PERSIAPAN, SIPIL, MEKANIKAL, LISTRIK, PENGECATAN, K3]
    subtotals = sections(
        detail, groups, numbering=dotted, subtotal="JUMLAH", details=True
    )
    total = detail.total("TOTAL", subtotals)
    detail.skip()
    sign_oe(detail, total_of(detail, total))
    summary(
        rekap,
        detail,
        7,
        [
            (str(i + 1), title, row)
            for i, ((title, _), row) in enumerate(zip(groups, subtotals, strict=True))
        ],
    )
    return case(
        "oe-02-rekap.xlsx",
        "Sheet REKAP di depan, penomoran 1 / 1.1, baris Keterangan Pekerjaan",
        [rekap, sheet],
        [detail],
        kind="OE",
        role="OE",
        summary_sheets=("REKAP",),
    )


ENGLISH = Columns(
    number="A",
    description=("B",),
    unit="C",
    volume="D",
    price_material="E",
    price_services="F",
    amount_material="G",
    amount_services="H",
)


def oe_judul_inggris() -> Case:
    sheet = xlsx.Sheet("OE")
    kop_oe(sheet, "Pemeliharaan Tangki Timbun T-03")
    simple_heading(
        sheet,
        7,
        {
            "A": "No",
            "B": "Description",
            "C": "Unit",
            "D": "Quantity",
            "E": "MATERIAL (IDR)",
            "F": "SERVICE (IDR)",
            "G": "TOTAL MATERIAL (IDR)",
            "H": "TOTAL SERVICE (IDR)",
        },
    )
    detail = Detail(sheet, ENGLISH, 8, header_rows=(7,))
    groups = [PERSIAPAN, PENGECATAN, MEKANIKAL, K3]
    subtotals = sections(
        detail, groups, numbering=lettered, subtotal="SUB TOTAL", details=True
    )
    total = detail.total("GRAND TOTAL", subtotals)
    detail.skip()
    sign_oe(detail, total_of(detail, total))
    return case(
        "oe-03-judul-inggris.xlsx",
        "Judul kolom bahasa Inggris, Unit sebelum Quantity",
        [sheet],
        [detail],
        kind="OE",
        role="OE",
        swap_risk=True,
    )


def oe_nomor_huruf() -> Case:
    sheet = xlsx.Sheet("RAB")
    kop_oe(sheet, "Perbaikan Instalasi Listrik Dermaga")
    standard_heading(sheet, 8, depth_columns="BD")
    columns = replace(STANDARD, description=("B",))
    detail = Detail(sheet, columns, 10, header_rows=(8, 9))
    bab = detail.group("PEKERJAAN LISTRIK", "A.")
    detail.group("Penarikan kabel daya", "1.", depth=1)
    detail.item("Kabel NYY 4 x 16 mm2", 145, "m'", 285_000, 22_500, number="a.")
    detail.detail("Termasuk klem dan label kabel", "-")
    detail.item("Kabel NYY 4 x 25 mm2", 60, "m'", 412_000, 27_500, number="b.")
    detail.item(
        "Terminasi kabel dan sepatu kabel", 12, "titik", 185_000, 95_000, number="c."
    )
    detail.group("Penerangan", "2.", depth=1)
    detail.item(
        "Lampu penerangan LED 100 W tahan ledak",
        18,
        "titik",
        4_650_000,
        375_000,
        number="a.",
    )
    detail.detail("Lengkap dengan bracket galvanis", "-")
    detail.detail("Uji nyala disaksikan pengawas", "-")
    detail.item("Tiang lampu galvanis 6 m", 6, "bh", 3_250_000, 850_000, number="b.")
    sub1 = detail.subtotal("JUMLAH A", bab)
    bab = detail.group("PEKERJAAN PENTANAHAN", "B.")
    detail.item(
        "Grounding dengan batang tembaga", 4, "titik", 1_950_000, 650_000, number="1."
    )
    detail.item("Kabel BC 50 mm2", 80, "m'", 95_000, 18_500, number="2.")
    detail.detail("Termasuk galian dan urugan kembali", "-")
    detail.item("Bak kontrol pentanahan", 4, "bh", 450_000, 275_000, number="3.")
    sub2 = detail.subtotal("JUMLAH B", bab)
    total = detail.total("JUMLAH TOTAL", [sub1, sub2])
    detail.skip()
    sign_oe(detail, total_of(detail, total))
    return case(
        "oe-04-nomor-huruf.xlsx",
        'Penomoran "A." / "1." / "a." dan baris "-" sebagai Keterangan Pekerjaan',
        [sheet],
        [detail],
        kind="OE",
        role="OE",
    )


def oe_tanpa_nomor() -> Case:
    sheet = xlsx.Sheet("Rincian")
    kop_oe(sheet, "Pengecatan Ulang Tangki dan Jalur Pipa")
    columns = Columns(
        description=("A",),
        volume="B",
        unit="C",
        price_material="D",
        price_services="E",
        amount_material="F",
        amount_services="G",
    )
    heading(
        sheet,
        7,
        {
            "A": "URAIAN",
            "B": "VOL",
            "C": "SAT",
            "D": "MATERIAL",
            "E": "JASA",
            "F": "JUMLAH MATERIAL",
            "G": "JUMLAH JASA",
        },
    )
    sheet.width("A", 52)
    detail = Detail(sheet, columns, 8, header_rows=(7,))
    subtotals = sections(
        detail, [PERSIAPAN, PENGECATAN, K3], numbering=unnumbered, subtotal="Sub Total"
    )
    total = detail.total("Total", subtotals)
    detail.skip()
    sign_oe(detail, total_of(detail, total))
    return case(
        "oe-05-tanpa-nomor.xlsx",
        "Tanpa kolom nomor sama sekali",
        [sheet],
        [detail],
        kind="OE",
        role="OE",
    )


def oe_total_kolom_lain() -> Case:
    sheet = xlsx.Sheet("Rincian OE")
    kop_oe(sheet, "Perbaikan Pagar dan Jalan Lingkungan")
    standard_heading(sheet, 8)
    detail = Detail(sheet, STANDARD, 10, header_rows=(8, 9))
    subtotals = sections(
        detail, [PERSIAPAN, SIPIL], numbering=roman, subtotal="SUBTOTAL BAB"
    )
    sheet.merge(f"G{detail.row}:H{detail.row}")
    total = detail.total("TOTAL", subtotals, text_column="G")
    sheet.merge(f"G{detail.row}:I{detail.row}")
    combined = detail.combined_total("TOTAL MATERIAL + JASA", total, "J", "G")
    detail.skip()
    sign_oe(detail, total_of(detail, combined), "D")
    return case(
        "oe-06-total-kolom-lain.xlsx",
        "TOTAL di kolom harga satuan; total Material + Jasa satu angka di kolom Jasa",
        [sheet],
        [detail],
        kind="OE",
        role="OE",
    )


def oe_tersembunyi() -> Case:
    sheet = xlsx.Sheet("Rincian OE")
    kop_oe(sheet, "Pemeliharaan Pompa dan Katup")
    standard_heading(sheet, 8)
    sheet.text("K8", "HARGA LAMA", xlsx.BOLD)
    # Harga Satuan Jasa is hidden but holds the prices; the old prices are a
    # hidden column to leave out.
    sheet.hidden_columns.update({xlsx.column_number("H"), xlsx.column_number("K")})
    detail = Detail(sheet, STANDARD, 10, header_rows=(8, 9))
    bab = detail.group("PEKERJAAN MEKANIKAL", "I")
    for i, (text, volume, unit, material, services) in enumerate(MEKANIKAL[1]):
        row = detail.item(
            text, volume, unit, material, services, number=str(i + 1), hidden=i == 3
        )
        if material is not None:
            sheet.number(f"K{row}", Decimal(material) * Decimal("0.92"), xlsx.MONEY)
    sub1 = detail.subtotal("SUBTOTAL BAB I", bab)
    bab = detail.group("PEKERJAAN K3 DAN LINGKUNGAN", "II")
    for i, line in enumerate(K3[1]):
        detail.item(*line, number=str(i + 1))
    sub2 = detail.subtotal("SUBTOTAL BAB II", bab)
    total = detail.total("TOTAL", [sub1, sub2])
    detail.skip()
    sign_oe(detail, total_of(detail, total), "D")
    data = xlsx.Sheet("Data", state="hidden")
    data.text("A1", "Daftar satuan")
    for i, unit in enumerate(("ls", "m'", "m2", "m3", "bh", "unit", "titik"), start=2):
        data.text(f"A{i}", unit)
    return case(
        "oe-07-tersembunyi.xlsx",
        "Kolom harga Jasa dan harga lama, satu Item Pekerjaan, sheet Data tersembunyi",
        [sheet, data],
        [detail],
        kind="OE",
        role="OE",
    )


def oe_baris_kosong() -> Case:
    sheet = xlsx.Sheet("Rincian OE")
    kop_oe(sheet, "Pemasangan Lampu Penerangan Area Tangki")
    standard_heading(sheet, 8)
    detail = Detail(sheet, STANDARD, 10, header_rows=(8, 9))
    subtotals = sections(
        detail, [PERSIAPAN, LISTRIK, K3], numbering=roman, subtotal="SUBTOTAL BAB"
    )
    total = detail.total("TOTAL", subtotals)
    detail.skip()
    sign_oe(detail, total_of(detail, total), "D")
    # Thousands of formatted empty rows, as a sheet copied down to its end.
    for row in range(detail.row + 5, detail.row + 4005):
        sheet.row_styles[row] = xlsx.BORDER
        for column in "ABCDEFGHIJ":
            sheet.styled(f"{column}{row}", xlsx.BORDER)
    return case(
        "oe-08-baris-kosong-berformat.xlsx",
        "4.000 baris kosong berformat di bawah tabel",
        [sheet],
        [detail],
        kind="OE",
        role="OE",
    )


def oe_salah_hitung() -> Case:
    sheet = xlsx.Sheet("Rincian OE")
    kop_oe(sheet, "Perbaikan Atap Gudang Pelumas")
    standard_heading(sheet, 8)
    detail = Detail(sheet, STANDARD, 10, header_rows=(8, 9))
    bab = detail.group("PEKERJAAN PERSIAPAN", "I")
    detail.item(*PERSIAPAN[1][0], number="1")
    detail.item(*PERSIAPAN[1][1], number="2")
    # Typed by hand without a volume: an amount with no volume or satuan.
    detail.item(
        "Biaya pengurusan izin kerja",
        None,
        None,
        None,
        None,
        number="3",
        written={"services": Decimal(1_500_000)},
    )
    sub1 = detail.subtotal("SUBTOTAL BAB I", bab)
    bab = detail.group("PEKERJAAN SIPIL", "II")
    detail.item(*SIPIL[1][0], number="1")
    # 4,25 m3 × Rp315.000 is Rp1.338.750; the file says Rp1.383.750.
    detail.item(*SIPIL[1][1], number="2", written={"material": Decimal(1_383_750)})
    for i, line in enumerate(SIPIL[1][2:5], start=3):
        detail.item(*line, number=str(i))
    # The items add up to Rp3.875.000 less than the SUBTOTAL Jasa says.
    expected = detail.sum_of(detail.items_under(bab), "services")
    assert expected is not None
    sub2 = detail.subtotal(
        "SUBTOTAL BAB II", bab, written={"services": expected + 3_875_000}
    )
    bab = detail.group("PEKERJAAN K3 DAN LINGKUNGAN", "III")
    for i, line in enumerate(K3[1]):
        detail.item(*line, number=str(i + 1))
    sub3 = detail.subtotal("SUBTOTAL BAB III", bab)
    total = detail.total("TOTAL", [sub1, sub2, sub3])
    detail.skip()
    sign_oe(detail, total_of(detail, total), "D")
    return case(
        "oe-09-salah-hitung.xlsx",
        "Kesalahan hitung disengaja: jumlah item, SUBTOTAL, dan item tanpa volume",
        [sheet],
        [detail],
        kind="OE",
        role="OE",
    )


def oe_pembulatan() -> Case:
    sheet = xlsx.Sheet("Rincian OE")
    kop_oe(sheet, "Penimbunan dan Pemadatan Area Parkir Truk")
    standard_heading(sheet, 8)
    detail = Detail(sheet, STANDARD, 10, header_rows=(8, 9))
    bab = detail.group("PEKERJAAN TANAH", "I")
    detail.item(
        "Galian tanah dengan alat berat",
        "87.114",
        "m3",
        "0",
        "141930.3",
        number="1",
        stored_volume="87.114000000000004",
        rounded=True,
    )
    detail.item(
        "Urugan sirtu dipadatkan",
        "23.75",
        "m3",
        "48215.5",
        "36420.25",
        number="2",
        rounded=True,
    )
    detail.item(
        "Pemadatan dengan vibro roller",
        "156.8",
        "m2",
        None,
        "12745.25",
        number="3",
        stored_volume="156.80000000000001",
        rounded=True,
    )
    sub1 = detail.subtotal("SUBTOTAL BAB I", bab)
    bab = detail.group("PEKERJAAN PERKERASAN", "II")
    detail.item(
        "Lapis pondasi agregat kelas A",
        "0.65",
        "m3",
        "2385000",
        "415750.5",
        number="1",
        stored_volume="0.65000000000000002",
        rounded=True,
    )
    detail.item(
        "Paving block tebal 8 cm",
        "312.4",
        "m2",
        "118725.75",
        "26350",
        number="2",
        rounded=True,
    )
    detail.item(
        "Kanstin beton pracetak",
        "96.35",
        "m'",
        "86412.5",
        "21875.75",
        number="3",
        rounded=True,
    )
    sub2 = detail.subtotal("SUBTOTAL BAB II", bab)
    total = detail.total("TOTAL", [sub1, sub2])
    detail.skip()
    sign_oe(detail, total_of(detail, total), "D")
    return case(
        "oe-10-pembulatan.xlsx",
        "Volume berpecahan, jumlah dibulatkan ke Rupiah; tidak ada yang salah",
        [sheet],
        [detail],
        kind="OE",
        role="OE",
    )


def oe_dua_rincian() -> Case:
    rekap = xlsx.Sheet("REKAP")
    kop_oe(rekap, "Pembangunan Rumah Genset", "REKAPITULASI OWNER ESTIMATE")
    sipil = xlsx.Sheet("SIPIL")
    kop_oe(sipil, "Pembangunan Rumah Genset - Pekerjaan Sipil")
    standard_heading(sipil, 8)
    first = Detail(sipil, STANDARD, 10, header_rows=(8, 9))
    groups_1 = [PERSIAPAN, SIPIL]
    subtotals_1 = sections(first, groups_1, numbering=roman, subtotal="SUBTOTAL BAB")
    total_1 = first.total("TOTAL PEKERJAAN SIPIL", subtotals_1)
    me = xlsx.Sheet("MEKANIKAL ELEKTRIKAL")
    kop_oe(me, "Pembangunan Rumah Genset - Pekerjaan Mekanikal dan Elektrikal")
    standard_heading(me, 8)
    second = Detail(me, STANDARD, 10, header_rows=(8, 9))
    groups_2 = [MEKANIKAL, LISTRIK]
    subtotals_2 = sections(
        second, groups_2, numbering=roman, subtotal="SUBTOTAL BAB", details=True
    )
    total_2 = second.total("TOTAL PEKERJAAN MEKANIKAL ELEKTRIKAL", subtotals_2)
    second.skip()
    sign_oe(second, total_of(first, total_1) + total_of(second, total_2), "D")
    heading(
        rekap, 7, {"A": "NO.", "B": "URAIAN PEKERJAAN", "C": "MATERIAL", "D": "JASA"}
    )
    for row, (number, title, detail, source) in enumerate(
        [
            ("I", "PEKERJAAN SIPIL", first, total_1),
            ("II", "PEKERJAAN MEKANIKAL ELEKTRIKAL", second, total_2),
        ],
        start=8,
    ):
        rekap.text(f"A{row}", number)
        rekap.text(f"B{row}", title)
        figures = detail.rows_by_row[source].figures
        for side, column, amount in (("material", "C", "I"), ("services", "D", "J")):
            rekap.number(
                f"{column}{row}",
                figures[side],
                xlsx.MONEY,
                f"'{detail.sheet.name}'!{amount}{source}",
            )
    rekap.text("B10", "TOTAL", xlsx.BOLD)
    for side, column in (("material", "C"), ("services", "D")):
        value = sum(
            (
                d.rows_by_row[r].figures[side] or Decimal(0)
                for d, r in ((first, total_1), (second, total_2))
            ),
            Decimal(0),
        )
        rekap.number(f"{column}10", value, xlsx.MONEY, f"SUM({column}8:{column}9)")
    return case(
        "oe-11-dua-rincian.xlsx",
        "Dua sheet rincian dan REKAP yang hanya mencetak Material dan Jasa terpisah",
        [rekap, sipil, me],
        [first, second],
        kind="OE",
        role="OE",
        summary_sheets=("REKAP",),
    )


def oe_baris_di_bawah_item() -> Case:
    sheet = xlsx.Sheet("RINCIAN OE")
    kop_oe(sheet, "Penggantian Jalur Pipa Penerimaan")
    standard_heading(sheet, 8, depth_columns="BD")
    columns = replace(STANDARD, description=("B",))
    detail = Detail(sheet, columns, 10, header_rows=(8, 9))
    bab = detail.group("PEKERJAAN PERSIAPAN", "1")
    for i, line in enumerate(PERSIAPAN[1][:2]):
        detail.item(*line, number=f"1.{i + 1}")
    sub1 = detail.subtotal("JUMLAH 1", bab)
    bab = detail.group("PEKERJAAN PERPIPAAN", "2")
    # Material only; its handling and welding, each with its own volume and
    # satuan, are rows "-" of Jasa only under it.
    pipe = detail.item(
        "Pengadaan pipa baja karbon 6 inci sch 40", 180, "m'", 1_965_000, number="2.1"
    )
    detail.item(
        "Handling dan pemasangan pipa 6 inci",
        180,
        "m'",
        None,
        185_000,
        number="-",
        under=pipe,
    )
    detail.item(
        "Pengelasan sambungan pipa 6 inci",
        32,
        "titik",
        None,
        425_000,
        number="-",
        under=pipe,
    )
    valve = detail.item(
        "Pengadaan gate valve 6 inci kelas 150", 4, "bh", 12_400_000, number="2.2"
    )
    # Unpriced: a Keterangan Pekerjaan of the valve, between it and its part.
    detail.detail("Lengkap dengan baut, mur dan gasket", "-")
    detail.item(
        "Pemasangan gate valve 6 inci",
        4,
        "bh",
        None,
        875_000,
        number="-",
        under=valve,
    )
    detail.item("Flange weld neck 6 inci", 16, "bh", 785_000, 95_000, number="2.3")
    # Both prices, and a part of Material only.
    pump = detail.item(
        "Pompa transfer sentrifugal 100 m3/jam",
        2,
        "unit",
        145_000_000,
        6_500_000,
        number="2.4",
    )
    detail.item(
        "Kopling fleksibel dan baseplate pompa",
        2,
        "set",
        8_750_000,
        number="-",
        under=pump,
    )
    detail.item(*MEKANIKAL[1][5], number="2.5")
    sub2 = detail.subtotal("JUMLAH 2", bab)
    bab = detail.group(K3[0], "3")
    for i, line in enumerate(K3[1]):
        detail.item(*line, number=f"3.{i + 1}")
    sub3 = detail.subtotal("JUMLAH 3", bab)
    total = detail.total("TOTAL", [sub1, sub2, sub3])
    detail.skip()
    sign_oe(detail, total_of(detail, total))
    return case(
        "oe-14-baris-di-bawah-item.xlsx",
        'Baris "-" berharga di bawah Item bernomor: bagian pekerjaannya, satu '
        "tingkat di bawahnya",
        [sheet],
        [detail],
        kind="OE",
        role="OE",
    )


# --- long files ---------------------------------------------------------------------

AREAS = (
    "Area Tangki T-01",
    "Area Tangki T-02",
    "Area Tangki T-03",
    "Jalur Dermaga",
    "Rumah Pompa",
    "Gardu Listrik",
    "Area Pengisian Truk",
    "Gedung Kantor",
    "Gudang Pelumas",
    "Area Parkir",
)
BASE: list[Line] = [
    *PERSIAPAN[1][2:],
    *SIPIL[1],
    *MEKANIKAL[1],
    *LISTRIK[1],
    *PENGECATAN[1],
]


def long_groups(
    seed: int, areas: int, items: int
) -> list[tuple[str, list[list[Line]]]]:
    """Bab per discipline, a sub-group per area, varied work lines."""
    rng = random.Random(seed)
    disciplines = [
        "PEKERJAAN SIPIL",
        "PEKERJAAN MEKANIKAL",
        "PEKERJAAN LISTRIK",
        "PEKERJAAN PENGECATAN",
        "PEKERJAAN PERPIPAAN",
        "PEKERJAAN STRUKTUR BAJA",
    ]
    out = []
    for title in disciplines:
        blocks = []
        for _ in range(areas):
            lines: list[Line] = []
            for text, volume, unit, material, services in rng.sample(BASE, items):
                factor = Decimal(rng.randint(85, 120)) / 100
                if unit != "ls":
                    volume = (Decimal(volume) * factor).quantize(Decimal("0.01"))
                material = (
                    None
                    if material is None
                    else int(Decimal(material) * Decimal(rng.randint(90, 110)) / 100)
                )
                services = (
                    None
                    if services is None
                    else int(Decimal(services) * Decimal(rng.randint(90, 110)) / 100)
                )
                lines.append((text, volume, unit, material, services))
            blocks.append(lines)
        out.append((title, blocks))
    return out


def write_long(
    detail: Detail, seed: int, areas: int, items: int, numbering: str
) -> list[tuple[str, str, int]]:
    """Bab → area → items, with Keterangan lines. Returns each Bab's number,
    title and SUBTOTAL row."""
    babs = []
    for b, (title, blocks) in enumerate(long_groups(seed, areas, items)):
        number = ROMAN[b] if numbering == "roman" else str(b + 1)
        bab = detail.group(title, number)
        for a, lines in enumerate(blocks):
            area = AREAS[a % len(AREAS)]
            sub = chr(65 + a) if numbering == "roman" else f"{b + 1}.{a + 1}"
            detail.group(area, sub, depth=1)
            for i, line in enumerate(lines):
                code = (
                    str(i + 1) if numbering == "roman" else f"{b + 1}.{a + 1}.{i + 1}"
                )
                detail.item(*line, number=code)
                for text in DETAILS.get(line[0], [])[:1]:
                    detail.detail(text)
        babs.append((number, title, detail.subtotal(f"SUBTOTAL {number}", bab)))
    return babs


def oe_panjang_pendek() -> Case:
    rekap = xlsx.Sheet("REKAP")
    kop_oe(
        rekap,
        "Revitalisasi Fasilitas Terminal BBM Contoh Utara",
        "REKAPITULASI OWNER ESTIMATE",
    )
    sheet = xlsx.Sheet("RINCIAN OE")
    kop_oe(sheet, "Revitalisasi Fasilitas Terminal BBM Contoh Utara")
    standard_heading(sheet, 8)
    detail = Detail(sheet, STANDARD, 10, header_rows=(8, 9))
    babs = write_long(detail, 12, areas=4, items=7, numbering="roman")
    total = detail.total("TOTAL", [row for _, _, row in babs])
    detail.skip()
    sign_oe(detail, total_of(detail, total), "D")
    summary(rekap, detail, 7, babs)
    return case(
        "oe-12-panjang.xlsx",
        "OE panjang (sekitar 250 baris), Bab dan area, REKAP",
        [rekap, sheet],
        [detail],
        kind="OE",
        role="OE",
        summary_sheets=("REKAP",),
    )


def oe_panjang_sekali() -> Case:
    cover = xlsx.Sheet("Cover")
    cover.text("A3", OWNER, xlsx.BOLD)
    cover.text("A5", "OWNER ESTIMATE")
    cover.text("A6", "Revitalisasi Menyeluruh Terminal BBM Contoh Selatan")
    cover.text("A8", "Tahun Anggaran 2026")
    summary_sheet = xlsx.Sheet("Summary")
    kop_oe(
        summary_sheet,
        "Revitalisasi Menyeluruh Terminal BBM Contoh Selatan",
        "SUMMARY OF OWNER ESTIMATE",
    )
    sheet = xlsx.Sheet("BOQ OE")
    kop_oe(sheet, "Revitalisasi Menyeluruh Terminal BBM Contoh Selatan")
    heading(
        sheet,
        8,
        {
            "A": "NO",
            "B": "DESCRIPTION",
            "C": "QUANTITY",
            "D": "UNIT",
            "E": "UNIT PRICE",
            "G": "TOTAL PRICE",
        },
    )
    heading(
        sheet,
        9,
        {
            "E": "MATERIAL (IDR)",
            "F": "SERVICE (IDR)",
            "G": "TOTAL MATERIAL (IDR)",
            "H": "TOTAL SERVICE (IDR)",
        },
    )
    for cells in ("A8:A9", "B8:B9", "C8:C9", "D8:D9", "E8:F8", "G8:H8"):
        sheet.merge(cells)
    for column, width in zip("ABCDEFGH", (8, 55, 10, 8, 16, 16, 19, 19), strict=True):
        sheet.width(column, width)
    detail = Detail(sheet, SIMPLE, 10, header_rows=(8, 9))
    babs = write_long(detail, 13, areas=10, items=10, numbering="dotted")
    total = detail.total("GRAND TOTAL", [row for _, _, row in babs])
    detail.skip()
    sign_oe(detail, total_of(detail, total))
    summary(summary_sheet, detail, 7, babs)
    return case(
        "oe-13-panjang-sekali.xlsx",
        "OE sangat panjang (sekitar 750 baris), judul Inggris, penomoran 1.1.1",
        [cover, summary_sheet, sheet],
        [detail],
        kind="OE",
        role="OE",
        summary_sheets=("Summary",),
        swap_risk=True,
    )


# --- the Rincian Penawaran files ---------------------------------------------------

VENDORS = (
    "PT Sinar Contoh Teknik",
    "CV Maju Contoh Mandiri",
    "PT Karya Contoh Rekayasa",
    "PT Bina Contoh Konstruksi",
    "PT Arus Contoh Elektrindo",
)


def rp_dasar() -> Case:
    vendor = VENDORS[0]
    sheet = xlsx.Sheet("BOQ")
    kop_vendor(sheet, vendor, "Perbaikan Rumah Pompa Transfer")
    simple_heading(
        sheet,
        8,
        {
            "A": "NO",
            "B": "URAIAN PEKERJAAN",
            "C": "VOL",
            "D": "SAT",
            "E": "HARGA SATUAN MATERIAL",
            "F": "HARGA SATUAN JASA",
            "G": "JUMLAH MATERIAL",
            "H": "JUMLAH JASA",
        },
    )
    detail = Detail(
        sheet,
        SIMPLE,
        9,
        header_rows=(8,),
        money=xlsx.MONEY0,
        volume_style=xlsx.THOUSANDS,
    )
    subtotals = sections(
        detail, [PERSIAPAN, MEKANIKAL, K3], numbering=roman, subtotal="JUMLAH"
    )
    total = detail.total("TOTAL", subtotals)
    detail.skip()
    sign_vendor(detail, vendor, total_of(detail, total))
    return case(
        "rp-01-dasar.xlsx",
        "Rincian Penawaran dasar dengan kop Vendor dan meterai",
        [sheet],
        [detail],
        kind="VENDOR_BID",
        role="VENDOR_BID",
    )


def rp_urutan_lain() -> Case:
    vendor = VENDORS[1]
    sheet = xlsx.Sheet("Penawaran")
    kop_vendor(sheet, vendor, "Penggantian Jalur Pipa Transfer")
    columns = Columns(
        number="A",
        description=("B",),
        unit="C",
        volume="D",
        price_material="E",
        price_services="F",
        amount_material="G",
        amount_services="H",
    )
    simple_heading(
        sheet,
        8,
        {
            "A": "No.",
            "B": "Uraian",
            "C": "Sat",
            "D": "Vol",
            "E": "Material",
            "F": "Jasa",
            "G": "Total Material",
            "H": "Total Jasa",
            "I": "Jumlah Harga",
        },
    )
    detail = Detail(sheet, columns, 9, header_rows=(8,), money=xlsx.MONEY0)
    subtotals = sections(
        detail,
        [PERSIAPAN, SIPIL, MEKANIKAL, K3],
        numbering=lettered,
        subtotal="Sub Jumlah",
        details=True,
    )
    # A Jumlah Harga column, Material + Jasa of every priced row.
    for expected in detail.rows:
        figures = expected.figures
        if "material" in figures and (figures["material"] or figures["services"]):
            row = expected.row
            value = (figures["material"] or Decimal(0)) + (
                figures["services"] or Decimal(0)
            )
            sheet.number(f"I{row}", value, xlsx.MONEY0, f"G{row}+H{row}")
    total = detail.total("JUMLAH TOTAL", subtotals)
    row = total
    figures = detail.rows_by_row[total].figures
    sheet.number(
        f"I{row}",
        (figures["material"] or 0) + (figures["services"] or 0),
        xlsx.MONEY0,
        f"G{row}+H{row}",
    )
    detail.skip()
    sign_vendor(detail, vendor, total_of(detail, total))
    return case(
        "rp-02-urutan-lain.xlsx",
        "Urutan kolom lain (Sat sebelum Vol), kolom Jumlah Harga tambahan",
        [sheet],
        [detail],
        kind="VENDOR_BID",
        role="VENDOR_BID",
    )


def rp_angka_teks() -> Case:
    vendor = VENDORS[2]
    sheet = xlsx.Sheet("Rincian Penawaran")
    kop_vendor(sheet, vendor, "Pemeliharaan Tangki Timbun T-03")
    simple_heading(
        sheet,
        8,
        {
            "A": "No",
            "B": "Uraian Pekerjaan",
            "C": "Volume",
            "D": "Satuan",
            "E": "Harga Satuan Material",
            "F": "Harga Satuan Jasa",
            "G": "Jumlah Material",
            "H": "Jumlah Jasa",
        },
    )
    detail = Detail(sheet, SIMPLE, 9, header_rows=(8,), typed=rupiah_text)
    subtotals = sections(
        detail, [PERSIAPAN, PENGECATAN, K3], numbering=roman, subtotal="Jumlah"
    )
    total = detail.total("Total", subtotals)
    detail.skip()
    sign_vendor(detail, vendor, total_of(detail, total))
    return case(
        "rp-03-angka-teks.xlsx",
        'Semua angka diketik sebagai teks, misalnya "Rp 1.250.000" dan volume "4,25"',
        [sheet],
        [detail],
        kind="VENDOR_BID",
        role="VENDOR_BID",
    )


def rp_harga_gabungan() -> Case:
    vendor = VENDORS[3]
    sheet = xlsx.Sheet("RAB Penawaran")
    kop_vendor(sheet, vendor, "Perbaikan Pagar dan Jalan Lingkungan")
    columns = Columns(
        number="A",
        description=("B",),
        volume="C",
        unit="D",
        price_combined="E",
        amount_combined="F",
    )
    simple_heading(
        sheet,
        8,
        {
            "A": "No",
            "B": "Uraian Pekerjaan",
            "C": "Volume",
            "D": "Satuan",
            "E": "Harga Satuan (Rp)",
            "F": "Jumlah Harga (Rp)",
        },
    )
    detail = Detail(sheet, columns, 9, header_rows=(8,), money=xlsx.MONEY0)
    sums = []
    for g, (title, lines) in enumerate([PERSIAPAN, SIPIL]):
        group = detail.group(title, ROMAN[g])
        for i, (text, volume, unit, material, services) in enumerate(lines):
            price = Decimal(material or 0) + Decimal(services or 0)
            detail.item(text, volume, unit, combined=price, number=str(i + 1))
        sums.append(detail.subtotal(f"Jumlah {ROMAN[g]}", group))
    total = detail.total("Total", sums)
    detail.skip()
    sign_vendor(detail, vendor, total_of(detail, total))
    return case(
        "rp-04-harga-gabungan.xlsx",
        "Satu kolom harga tanpa Material/Jasa (Harga Gabungan)",
        [sheet],
        [detail],
        kind="VENDOR_BID",
        role="VENDOR_BID",
    )


def rp_jumlah_saja() -> Case:
    vendor = VENDORS[4]
    sheet = xlsx.Sheet("BOQ")
    kop_vendor(sheet, vendor, "Pemasangan Lampu Penerangan Area Tangki")
    columns = Columns(
        number="A",
        description=("B",),
        volume="C",
        unit="D",
        amount_material="E",
        amount_services="F",
    )
    simple_heading(
        sheet,
        8,
        {
            "A": "No",
            "B": "Uraian",
            "C": "Vol",
            "D": "Sat",
            "E": "Jumlah Material",
            "F": "Jumlah Jasa",
        },
    )
    detail = Detail(sheet, columns, 9, header_rows=(8,), money=xlsx.MONEY0)
    subtotals = sections(
        detail, [PERSIAPAN, LISTRIK], numbering=roman, subtotal="Jumlah"
    )
    total = detail.total("Total", subtotals)
    detail.skip()
    sign_vendor(detail, vendor, total_of(detail, total))
    return case(
        "rp-05-jumlah-saja.xlsx",
        "Hanya kolom jumlah, tanpa harga satuan",
        [sheet],
        [detail],
        kind="VENDOR_BID",
        role="VENDOR_BID",
    )


def rp_material_jasa_mirip() -> Case:
    vendor = VENDORS[0]
    sheet = xlsx.Sheet("BOQ")
    kop_vendor(sheet, vendor, "Pemeliharaan Pompa dan Katup")
    columns = Columns(
        number="A",
        description=("B",),
        volume="C",
        unit="D",
        price_services="E",
        price_material="F",
        amount_services="G",
        amount_material="H",
    )
    heading(
        sheet,
        8,
        {
            "A": "No",
            "B": "Uraian",
            "C": "Vol",
            "D": "Sat",
            "E": "Harga Satuan (Rp)",
            "G": "Jumlah (Rp)",
        },
    )
    heading(sheet, 9, {"E": "Upah", "F": "Bahan", "G": "Upah", "H": "Bahan"})
    for cells in ("A8:A9", "B8:B9", "C8:C9", "D8:D9", "E8:F8", "G8:H8"):
        sheet.merge(cells)
    detail = Detail(sheet, columns, 10, header_rows=(8, 9), money=xlsx.MONEY0)
    lines: list[Line] = [
        ("Overhaul pompa sentrifugal 50 m3/jam", 2, "unit", 18_500_000, 16_750_000),
        ("Penggantian mechanical seal", 4, "set", 6_250_000, 5_400_000),
        ("Penggantian bearing pompa", 8, "bh", 1_850_000, 1_625_000),
        ("Kalibrasi pressure gauge", 12, "bh", 450_000, 525_000),
        ("Servis katup kontrol 4 inci", 6, "bh", 3_250_000, 3_650_000),
        ("Penggantian packing katup", 10, "bh", 725_000, 690_000),
        ("Alignment pompa dan motor", 2, "unit", 2_150_000, 2_450_000),
    ]
    subtotals = sections(
        detail,
        [("PEKERJAAN POMPA DAN KATUP", lines), K3],
        numbering=roman,
        subtotal="Jumlah",
    )
    total = detail.total("Total", subtotals)
    detail.skip()
    sign_vendor(detail, vendor, total_of(detail, total))
    return case(
        "rp-06-material-jasa-mirip.xlsx",
        'Jasa sebelum Material, judul "Upah" dan "Bahan", besaran harganya mirip',
        [sheet],
        [detail],
        kind="VENDOR_BID",
        role="VENDOR_BID",
        swap_risk=True,
    )


def rp_jenis_pekerjaan() -> Case:
    vendor = VENDORS[1]
    sheet = xlsx.Sheet("Rincian")
    kop_vendor(sheet, vendor, "Perbaikan Instalasi Air Bersih")
    heading(
        sheet,
        8,
        {
            "A": "No",
            "B": "Jenis Pekerjaan",
            "C": "Qty",
            "D": "Unit",
            "E": "Harga Satuan (Rp)",
            "G": "Total Harga (Rp)",
        },
    )
    heading(sheet, 9, {"E": "Material", "F": "Jasa", "G": "Material", "H": "Jasa"})
    for cells in ("A8:A9", "B8:B9", "C8:C9", "D8:D9", "E8:F8", "G8:H8"):
        sheet.merge(cells)
    detail = Detail(sheet, SIMPLE, 10, header_rows=(8, 9), money=xlsx.MONEY0)
    a = detail.group("PEKERJAAN PERPIPAAN", "A")
    detail.item("Pembongkaran pipa lama", 1, "ls", None, 3_750_000, number="1")
    detail.group("Pemasangan pipa galvanis medium", "2", depth=1)
    detail.item("Pipa galvanis 2 inci", 96, "m'", 168_000, 32_500, number="-")
    detail.item("Pipa galvanis 1 inci", 48, "m'", 84_500, 24_000, number="-")
    detail.item("Fitting dan aksesoris", 1, "ls", 4_850_000, 1_250_000, number="-")
    detail.end_group()
    detail.item("Pompa booster 1,5 kW", 2, "unit", 9_750_000, 1_150_000, number="3")
    detail.detail("Merk : setara")
    detail.detail("Lengkap dengan pressure tank 100 liter")
    sub_a = detail.subtotal("Sub Total A", a)
    b = detail.group("PEKERJAAN SIPIL PENDUKUNG", "B")
    detail.item("Galian dan urugan jalur pipa", "38.5", "m3", None, 92_500, number="1")
    detail.item("Bak kontrol pasangan bata", 4, "bh", 850_000, 650_000, number="2")
    detail.item(
        "Perbaikan perkerasan bekas galian", 24, "m2", 165_000, 85_000, number="3"
    )
    sub_b = detail.subtotal("Sub Total B", b)
    total = detail.total("Total Harga", [sub_a, sub_b])
    detail.skip()
    sign_vendor(detail, vendor, total_of(detail, total))
    return case(
        "rp-07-jenis-pekerjaan.xlsx",
        'Judul "Jenis Pekerjaan"/"Qty", item bernomor "-" di bawah sub-kelompok',
        [sheet],
        [detail],
        kind="VENDOR_BID",
        role="VENDOR_BID",
    )


def rp_salah_hitung_total() -> Case:
    vendor = VENDORS[2]
    rekap = xlsx.Sheet("Rekapitulasi")
    kop_vendor(rekap, vendor, "Pengecatan Ulang Tangki dan Jalur Pipa")
    sheet = xlsx.Sheet("BOQ")
    kop_vendor(sheet, vendor, "Pengecatan Ulang Tangki dan Jalur Pipa")
    simple_heading(
        sheet,
        8,
        {
            "A": "NO",
            "B": "URAIAN PEKERJAAN",
            "C": "VOL",
            "D": "SAT",
            "E": "HARGA SATUAN MATERIAL",
            "F": "HARGA SATUAN JASA",
            "G": "JUMLAH MATERIAL",
            "H": "JUMLAH JASA",
        },
    )
    detail = Detail(sheet, SIMPLE, 9, header_rows=(8,), money=xlsx.MONEY0)
    groups = [PERSIAPAN, PENGECATAN, K3]
    subtotals = sections(detail, groups, numbering=roman, subtotal="JUMLAH")
    right = detail.sum_of(subtotals, "services")
    assert right is not None
    # The TOTAL Jasa says Rp1.000.000 more than its Bab add up to.
    total = detail.total("TOTAL", subtotals, written={"services": right + 1_000_000})
    detail.skip()
    sign_vendor(detail, vendor, total_of(detail, total))
    bab_two = detail.rows_by_row[subtotals[1]].figures["material"]
    assert bab_two is not None
    # The Rekapitulasi types Bab II Material Rp250.000 short.
    summary(
        rekap,
        detail,
        8,
        [
            (ROMAN[i], title, row)
            for i, ((title, _), row) in enumerate(zip(groups, subtotals, strict=True))
        ],
        written={1: {"material": bab_two - 250_000}},
    )
    return case(
        "rp-08-salah-hitung-total.xlsx",
        "Kesalahan hitung disengaja: TOTAL dan Rekapitulasi tidak sama dengan rincian",
        [rekap, sheet],
        [detail],
        kind="VENDOR_BID",
        role="VENDOR_BID",
        summary_sheets=("Rekapitulasi",),
        labels=(Label("BOQ", "SUMMARY_TOTAL", (total,), sheet_warning=True),),
    )


def rp_tempat_salah() -> Case:
    vendor = VENDORS[3]
    sheet = xlsx.Sheet("Penawaran Harga")
    kop_vendor(sheet, vendor, "Perbaikan Atap Gudang Pelumas")
    simple_heading(
        sheet,
        8,
        {
            "A": "No",
            "B": "Deskripsi",
            "C": "Volume",
            "D": "Satuan",
            "E": "Harga Material",
            "F": "Harga Jasa",
            "G": "Jumlah Material",
            "H": "Jumlah Jasa",
        },
    )
    detail = Detail(sheet, SIMPLE, 9, header_rows=(8,), money=xlsx.MONEY0)
    subtotals = sections(detail, [PERSIAPAN, SIPIL], numbering=roman, subtotal="Jumlah")
    total = detail.total("Total", subtotals)
    detail.skip()
    sign_vendor(detail, vendor, total_of(detail, total))
    return case(
        "rp-09-tempat-salah.xlsx",
        'Rincian Penawaran yang diunggah di tempat OE; judul "Deskripsi"',
        [sheet],
        [detail],
        kind="VENDOR_BID",
        role="OE",
        labels=(Label("Penawaran Harga", "KIND_MISMATCH", sheet_warning=True),),
    )


def rp_panjang() -> Case:
    vendor = VENDORS[4]
    rekap = xlsx.Sheet("Rekapitulasi")
    kop_vendor(rekap, vendor, "Revitalisasi Fasilitas Terminal BBM Contoh Timur")
    sheet = xlsx.Sheet("BOQ")
    kop_vendor(sheet, vendor, "Revitalisasi Fasilitas Terminal BBM Contoh Timur")
    simple_heading(
        sheet,
        8,
        {
            "A": "NO",
            "B": "URAIAN PEKERJAAN",
            "C": "VOL",
            "D": "SAT",
            "E": "HARGA SATUAN MATERIAL",
            "F": "HARGA SATUAN JASA",
            "G": "JUMLAH MATERIAL",
            "H": "JUMLAH JASA",
        },
    )
    detail = Detail(sheet, SIMPLE, 9, header_rows=(8,), money=xlsx.MONEY0)
    babs = write_long(detail, 23, areas=6, items=9, numbering="roman")
    total = detail.total("TOTAL", [row for _, _, row in babs])
    detail.skip()
    sign_vendor(detail, vendor, total_of(detail, total))
    summary(rekap, detail, 8, babs)
    return case(
        "rp-10-panjang.xlsx",
        "Rincian Penawaran panjang (sekitar 400 baris) dengan Rekapitulasi",
        [rekap, sheet],
        [detail],
        kind="VENDOR_BID",
        role="VENDOR_BID",
        summary_sheets=("Rekapitulasi",),
    )


# --- not an input ---------------------------------------------------------------------


def lain_jadwal() -> Case:
    sheet = xlsx.Sheet("Jadwal")
    sheet.text("A1", VENDORS[0], xlsx.BOLD)
    sheet.text("A3", "JADWAL PELAKSANAAN PEKERJAAN", xlsx.BOLD)
    sheet.text("A4", "Pekerjaan : Perbaikan Rumah Pompa Transfer")
    heading(
        sheet,
        6,
        {
            "A": "No",
            "B": "Uraian Pekerjaan",
            "C": "Bobot (%)",
            **{chr(68 + w): f"Minggu {w + 1}" for w in range(8)},
        },
    )
    rng = random.Random(7)
    lines = [text for text, *_ in [*PERSIAPAN[1], *MEKANIKAL[1], *K3[1]]]
    weights = [Decimal(rng.randint(2, 12)) for _ in lines]
    scale = Decimal(100) / sum(weights)
    for i, (text, weight) in enumerate(zip(lines, weights, strict=True)):
        row = 7 + i
        sheet.text(f"A{row}", str(i + 1))
        sheet.text(f"B{row}", text)
        share = (weight * scale / 100).quantize(Decimal("0.0001"))
        sheet.number(f"C{row}", share, xlsx.PERCENT)
        start = rng.randint(0, 5)
        for week in range(start, min(8, start + rng.randint(1, 3))):
            sheet.text(f"{chr(68 + week)}{row}", "x")
    row = 7 + len(lines)
    sheet.text(f"B{row}", "Jumlah")
    sheet.number(f"C{row}", 1, xlsx.PERCENT, f"SUM(C7:C{row - 1})")
    return Case(
        name="lain-01-jadwal.xlsx",
        about="Bukan OE atau Rincian Penawaran: jadwal pelaksanaan dengan bobot",
        content=xlsx.workbook(sheet),
        document_kind="NOT_INPUT",
        role="VENDOR_BID",
        tables=(),
    )


# --- a pair whose number moves into the description column -----------------------

# As in Pertamina's OE and Rincian Penawaran: Bab and their first level are
# numbered in A with the text in B; deeper rows are numbered in B with the text
# in C. Column B is the description of the one and the number of the other.
MOVING = Columns(
    number="A",
    numbers=("A", "A", "B"),
    description=("B", "B", "C"),
    volume="E",
    unit="F",
    price_material="G",
    price_services="H",
    amount_material="I",
    amount_services="J",
)
MOVING_OE = "oe-15-nomor-bergeser.xlsx"
MOVING_VENDOR = "rp-11-nomor-bergeser.xlsx"


def _moving(detail: Detail, price: Callable[[int | str | None], int | None]) -> int:
    """The work of both files of the pair, priced by `price`; the TOTAL row."""

    def priced(line: Line) -> Line:
        text, volume, unit, material, services = line
        return text, volume, unit, price(material), price(services)

    bab = detail.group("PEKERJAAN PERSIAPAN", "I")
    for i, line in enumerate(PERSIAPAN[1][:3]):
        detail.item(*priced(line), number=f"1.{i + 1}")
    detail.detail("Termasuk pengangkutan ke lokasi", number="-")
    sub1 = detail.subtotal("SUBTOTAL", bab)
    bab = detail.group("PEKERJAAN SIPIL", "II")
    detail.group("Pekerjaan Rumah Pompa", "2.1", depth=1)
    detail.group("Pekerjaan Pondasi", "2.1.1", depth=2)
    for i, line in enumerate(SIPIL[1][:4]):
        detail.item(*priced(line), number=f"2.1.1.{i + 1}")
    detail.group("Pekerjaan Dinding", "2.1.2", depth=2)
    for i, line in enumerate(SIPIL[1][5:7]):
        detail.item(*priced(line), number=f"2.1.2.{i + 1}")
    sub2 = detail.subtotal("SUBTOTAL", bab)
    return detail.total("TOTAL", [sub1, sub2])


def oe_nomor_bergeser() -> Case:
    sheet = xlsx.Sheet("Rincian OE")
    kop_oe(sheet, "Perbaikan Rumah Pompa Transfer")
    standard_heading(sheet, 8)
    # Answered as the AI answered a real OE: A and B numbering, the text of
    # Bab and their first level pointed to in B.
    columns = replace(MOVING, answered_numbers=("A", "B"))
    detail = Detail(sheet, columns, 10, header_rows=(8, 9))
    total = _moving(detail, lambda value: None if value is None else int(value))
    detail.skip()
    sign_oe(detail, total_of(detail, total), "D")
    return case(
        MOVING_OE,
        "Nomor baris dalam di kolom uraian baris atas; dijawab B sebagai nomor",
        [sheet],
        [detail],
        kind="OE",
        role="OE",
        pair=MOVING_VENDOR,
    )


def rp_nomor_bergeser() -> Case:
    vendor = VENDORS[1]
    sheet = xlsx.Sheet("BOQ")
    kop_vendor(sheet, vendor, "Perbaikan Rumah Pompa Transfer")
    standard_heading(sheet, 8)
    # Answered as the AI answered the real Rincian Penawaran: B as description.
    detail = Detail(sheet, MOVING, 10, header_rows=(8, 9))
    total = _moving(
        detail,
        lambda value: None if value is None else int(Decimal(value) * Decimal("1.08")),
    )
    detail.skip()
    sign_vendor(detail, vendor, total_of(detail, total))
    return case(
        MOVING_VENDOR,
        "Pasangan oe-15: nomor bergeser ke kolom uraian; dijawab B sebagai uraian",
        [sheet],
        [detail],
        kind="VENDOR_BID",
        role="VENDOR_BID",
        pair=MOVING_OE,
    )


BUILDERS = (
    oe_dasar,
    oe_rekap,
    oe_judul_inggris,
    oe_nomor_huruf,
    oe_tanpa_nomor,
    oe_total_kolom_lain,
    oe_tersembunyi,
    oe_baris_kosong,
    oe_salah_hitung,
    oe_pembulatan,
    oe_dua_rincian,
    oe_panjang_pendek,
    oe_panjang_sekali,
    oe_baris_di_bawah_item,
    oe_nomor_bergeser,
    rp_dasar,
    rp_urutan_lain,
    rp_angka_teks,
    rp_harga_gabungan,
    rp_jumlah_saja,
    rp_material_jasa_mirip,
    rp_jenis_pekerjaan,
    rp_salah_hitung_total,
    rp_tempat_salah,
    rp_panjang,
    rp_nomor_bergeser,
    lain_jadwal,
)


def all_cases() -> list[Case]:
    return [build() for build in BUILDERS]
