"""Independent demo documents, never renamed or derived from internal sources."""

import io
import zipfile
from xml.sax.saxutils import escape

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject


def form_a5(vendor, *, goods=1200, services=1060, knb=100):
    """A fictional positioned table with 80% TKDN in both cost categories."""
    rows = [
        (750, [(20, "Form A5 Pernyataan Komitmen TKDN")]),
        (700, [(20, "Nama Penyedia Jasa"), (200, ":"), (215, vendor)]),
        (670, [(300, "Dalam"), (390, "Luar"), (480, "Total"), (570, "%TKDN")]),
        (650, [(300, "a"), (390, "b"), (480, "c = a + b"), (570, "d = a / c")]),
        (630, [(20, "I Barang")]),
        (
            610,
            [
                (20, "Sub Jumlah"),
                (300, str(goods * 4 // 5)),
                (390, str(goods // 5)),
                (480, f"{goods:,}"),
                (570, "80.00%"),
            ],
        ),
        (590, [(20, "II Jasa")]),
        (
            570,
            [
                (20, "Sub Jumlah"),
                (300, str(services * 4 // 5)),
                (390, str(services // 5)),
                (480, f"{services:,}"),
                (570, "80.00%"),
            ],
        ),
        (550, [(20, "III Jumlah Biaya Barang + Jasa"), (480, f"{goods + services:,}")]),
        (530, [(20, "B Komponen Bukan Biaya"), (480, f"{knb:,}")]),
        (510, [(20, "C Jumlah Nilai Penawaran"), (480, f"{goods + services + knb:,}")]),
    ]
    writer = PdfWriter()
    page = writer.add_blank_page(width=650, height=800)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject(
                {NameObject("/F1"): writer._add_object(font)}
            )
        }
    )
    operations = [f"{x} 500 0.5 190 re f" for x in (270, 360, 450, 540, 630)]
    for y, cells in rows:
        for x, text in cells:
            literal = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            operations.append(f"BT /F1 9 Tf 1 0 0 1 {x} {y} Tm ({literal}) Tj ET")
    stream = DecodedStreamObject()
    stream.set_data("\n".join(operations).encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    writer.close()
    return output.getvalue()


def _text(coordinate, text):
    return f'<c r="{coordinate}" t="inlineStr"><is><t>{escape(text)}</t></is></c>'


def _number(coordinate, text):
    return "" if text is None else f'<c r="{coordinate}"><v>{escape(str(text))}</v></c>'


def workbook(items, *, groups=2):
    """Explicit groups with code, description, quantity, unit and two prices."""
    headers = [
        _text("A1", "Code"),
        _text("B1", "Description"),
        _text("D1", "Quantity"),
        _text("E1", "Unit"),
    ]
    second, third, merges = [], [], ["B1:C3"]
    for index in range(groups):
        cols = tuple(chr(ord("F") + index * 4 + offset) for offset in range(4))
        headers.append(_text(cols[0] + "1", f"Explicit Set {index + 1}"))
        second.extend(
            (_text(cols[0] + "2", "Unit Price"), _text(cols[2] + "2", "Amount"))
        )
        third.extend(
            _text(col + "3", category)
            for col, category in zip(
                cols, ("Material", "Service", "Material", "Service"), strict=True
            )
        )
        merges.extend(
            (
                f"{cols[0]}1:{cols[3]}1",
                f"{cols[0]}2:{cols[1]}2",
                f"{cols[2]}2:{cols[3]}2",
            )
        )
    rows = [
        f'<row r="{n}">{"".join(cells)}</row>'
        for n, cells in enumerate((headers, second, third), 1)
    ]
    for row, (code, description, quantity, unit, material, service) in enumerate(
        items, 5
    ):
        cells = [
            _text(f"A{row}", code),
            _text(f"B{row}", description),
            _number(f"D{row}", quantity),
            _text(f"E{row}", unit),
        ]
        for group in range(groups):
            cells.extend(
                (
                    _number(f"{chr(ord('F') + group * 4)}{row}", material),
                    _number(f"{chr(ord('G') + group * 4)}{row}", service),
                )
            )
        rows.append(f'<row r="{row}">{"".join(cells)}</row>')
    sheet = (
        "<sheetData>"
        + "".join(rows)
        + "</sheetData><mergeCells>"
        + "".join(f'<mergeCell ref="{ref}"/>' for ref in merges)
        + "</mergeCells>"
    )
    base = "http://schemas.openxmlformats.org"
    ns = f"{base}/spreadsheetml/2006/main"
    rel = f"{base}/package/2006/relationships"
    doc = f"{base}/officeDocument/2006/relationships"
    content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml."
    parts = {
        "[Content_Types].xml": (
            f'<Types xmlns="{base}/package/2006/content-types">'
            '<Override PartName="/xl/workbook.xml" '
            f'ContentType="{content_type}sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            f'ContentType="{content_type}worksheet+xml"/></Types>'
        ),
        "_rels/.rels": (
            f'<Relationships xmlns="{rel}"><Relationship Id="r1" '
            f'Type="{doc}/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ),
        "xl/workbook.xml": (
            f'<workbook xmlns="{ns}" xmlns:r="{doc}"><sheets>'
            '<sheet name="Independent Synthetic" sheetId="1" r:id="r1"/>'
            "</sheets></workbook>"
        ),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{rel}"><Relationship Id="r1" '
            f'Type="{doc}/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>"
        ),
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{ns}">{sheet}</worksheet>',
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, content in parts.items():
            archive.writestr(path, content)
    return output.getvalue()
