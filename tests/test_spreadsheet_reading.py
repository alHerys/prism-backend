"""Reading an OE or Rincian Penawaran XLSX on the server, through the HTTP API.

A fake AI answers the structure; every workbook is built here and every value
is invented. The fake records what was sent to it: that part of the reader's
contract (which cells go out, and how numbers are written) is tested on purpose.
Nothing here reaches Gemini.
"""

import asyncio
import copy
import io
import json
import zipfile
from xml.sax.saxutils import escape

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.modules.documents.infrastructure.validation import (
    CT_NS,
    DOC_REL_NS,
    REL_NS,
    SHEET_NS,
    WORKBOOK_TYPE,
    WORKSHEET_TYPE,
)
from app.modules.extraction.contracts import ExtractionFailed
from app.modules.extraction.providers.gemini import GeminiProvider
from app.modules.extraction.selection import select_spreadsheet_client
from app.modules.extraction.spreadsheet.request import ANSWER_SCHEMA, INSTRUCTIONS
from app.modules.extraction.structured import (
    StructuredReply,
    StructuredRequest,
    Usage,
)
from tests.linked_workbook import linked_workbook
from tests.stored_files import name_file, stored_file
from tests.test_gemini_extraction import KEY, Script, Sleeps
from tests.test_stored_documents import HTTPS, code
from tests.xls_builder import XlsSheet, make_xls

REQUEST = StructuredRequest("Read it.", "{}", {"type": "object"}, 1024)

# --- workbooks ----------------------------------------------------------------


def text(ref: str, value: str) -> str:
    return f'<c r="{ref}" t="inlineStr"><is><t>{escape(value)}</t></is></c>'


def number(ref: str, raw: str | None, *, formula=None, style=None) -> str:
    s = f' s="{style}"' if style is not None else ""
    f = f"<f>{escape(formula)}</f>" if formula is not None else ""
    v = f"<v>{raw}</v>" if raw is not None else ""
    return f'<c r="{ref}"{s}>{f}{v}</c>'


def row(r: int, *cells: str, hidden=False, style=None) -> str:
    attributes = ' hidden="1"' if hidden else ""
    if style is not None:
        attributes += f' s="{style}" customFormat="1"'
    return f'<row r="{r}"{attributes}>{"".join(cells)}</row>'


def sheet(name, *rows, columns="", merged=(), state=None) -> dict:
    body = f"<cols>{columns}</cols>" if columns else ""
    body += f"<sheetData>{''.join(rows)}</sheetData>"
    if merged:
        body += (
            f'<mergeCells count="{len(merged)}">'
            + "".join(f'<mergeCell ref="{ref}"/>' for ref in merged)
            + "</mergeCells>"
        )
    return {"name": name, "body": body, "state": state}


# Sheets that are not worksheets: (folder, content type, relationship, root).
SHEET_KINDS = {
    "worksheet": ("worksheets", WORKSHEET_TYPE, f"{DOC_REL_NS}/worksheet", None),
    "chartsheet": (
        "chartsheets",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.chartsheet+xml",
        f"{DOC_REL_NS}/chartsheet",
        f'<chartsheet xmlns="{SHEET_NS}"><sheetViews><sheetView workbookViewId="0"/>'
        "</sheetViews></chartsheet>",
    ),
    "macrosheet": (
        "macrosheets",
        "application/vnd.ms-excel.macrosheet+xml",
        "http://schemas.microsoft.com/office/2006/relationships/xlMacrosheet",
        f'<xm:macrosheet xmlns="{SHEET_NS}" '
        'xmlns:xm="http://schemas.microsoft.com/office/excel/2006/main"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>Makro rahasia</t></is></c>'
        '<c r="A2"><f>EXEC("calc")</f></c></row></sheetData></xm:macrosheet>',
    ),
}
MACRO_WORKBOOK_TYPE = "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
VBA_RELATION = "http://schemas.microsoft.com/office/2006/relationships/vbaProject"


def chart_sheet(name: str) -> dict:
    return {"name": name, "body": "", "state": None, "kind": "chartsheet"}


def macro_sheet(name: str) -> dict:
    return {"name": name, "body": "", "state": None, "kind": "macrosheet"}


def workbook(
    *sheets: dict,
    styles: str | None = None,
    macros: bool = False,
    dimension: str | None = None,
) -> bytes:
    """An XLSX; with `macros`, an XLSM: the macro-enabled workbook type and a
    VBA project, as Excel writes them."""
    main = MACRO_WORKBOOK_TYPE if macros else WORKBOOK_TYPE
    overrides = [f'<Override PartName="/xl/workbook.xml" ContentType="{main}"/>']
    relations, entries, parts = [], [], {}
    for index, item in enumerate(sheets, start=1):
        folder, content_type, relation, root = SHEET_KINDS[
            item.get("kind", "worksheet")
        ]
        part = f"{folder}/sheet{index}.xml"
        overrides.append(
            f'<Override PartName="/xl/{part}" ContentType="{content_type}"/>'
        )
        relations.append(
            f'<Relationship Id="r{index}" Type="{relation}" Target="{part}"/>'
        )
        state = f' state="{item["state"]}"' if item["state"] else ""
        entries.append(
            f'<sheet name="{escape(item["name"])}" sheetId="{index}"{state} '
            f'r:id="r{index}"/>'
        )
        dimension_ref = f'<dimension ref="{dimension}"/>' if dimension else ""
        parts[f"xl/{part}"] = root or (
            f'<worksheet xmlns="{SHEET_NS}">{dimension_ref}{item["body"]}</worksheet>'
        )
    if macros:
        overrides.append(
            '<Default Extension="bin" '
            'ContentType="application/vnd.ms-office.vbaProject"/>'
        )
        relations.append(
            f'<Relationship Id="v1" Type="{VBA_RELATION}" Target="vbaProject.bin"/>'
        )
        parts["xl/vbaProject.bin"] = VBA_PROJECT
    if styles is not None:
        relations.append(
            f'<Relationship Id="s1" Type="{DOC_REL_NS}/styles" Target="styles.xml"/>'
        )
        parts["xl/styles.xml"] = f'<styleSheet xmlns="{SHEET_NS}">{styles}</styleSheet>'
    parts |= {
        "[Content_Types].xml": f'<Types xmlns="{CT_NS}">{"".join(overrides)}</Types>',
        "_rels/.rels": (
            f'<Relationships xmlns="{REL_NS}"><Relationship Id="r1" '
            f'Type="{DOC_REL_NS}/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ),
        "xl/workbook.xml": (
            f'<workbook xmlns="{SHEET_NS}" xmlns:r="{DOC_REL_NS}"><sheets>'
            + "".join(entries)
            + "</sheets></workbook>"
        ),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{REL_NS}">{"".join(relations)}</Relationships>'
        ),
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, value in parts.items():
            archive.writestr(name, value)
    return output.getvalue()


# Stands in for a VBA project: PRISM keeps it, never reads or runs it.
VBA_PROJECT = b'\xd0\xcf\x11\xe0 Sub Auto_Open(): Shell "calc": End Sub'


# An invented OE: a kop, one header row, one Kelompok Pekerjaan with one Item
# Pekerjaan, and a TOTAL printed in the Jasa column.
HEADER = row(
    3,
    text("A3", "No"),
    text("B3", "Uraian"),
    text("C3", "Vol"),
    text("D3", "Sat"),
    text("E3", "Harga Satuan Material"),
    text("F3", "Harga Satuan Jasa"),
    text("G3", "Jumlah Material"),
    text("H3", "Jumlah Jasa"),
)
RAB = sheet(
    "RAB",
    row(1, text("A1", "OWNER ESTIMATE PEKERJAAN FIKTIF")),
    HEADER,
    row(4, text("A4", "I"), text("B4", "PEKERJAAN PERSIAPAN")),
    row(
        5,
        text("A5", "1"),
        text("B5", "Mobilisasi alat"),
        number("C5", "2"),
        text("D5", "ls"),
        number("E5", "1500000"),
        number("F5", "250000.5"),
        number("G5", "3000000", formula="C5*E5"),
        number("H5", "500001", formula="C5*F5"),
    ),
    row(
        6,
        text("B6", "TOTAL"),
        '<c r="C6" t="str"><f>IF(H6&gt;0,"lengkap","")</f><v>lengkap</v></c>',
        number("H6", "3500001", formula="G5+H5"),
    ),
)
COLUMNS = [
    {"column": "A", "role": "NUMBER"},
    {"column": "B", "role": "DESCRIPTION"},
    {"column": "C", "role": "VOLUME"},
    {"column": "D", "role": "UNIT"},
    {"column": "E", "role": "UNIT_PRICE_MATERIAL"},
    {"column": "F", "role": "UNIT_PRICE_SERVICES"},
    {"column": "G", "role": "AMOUNT_MATERIAL"},
    {"column": "H", "role": "AMOUNT_SERVICES"},
]
ANSWER = {
    "document_kind": "OE",
    "price_groups": 1,
    "summary_sheets": [],
    "tables": [
        {
            "sheet": "RAB",
            "header_rows": [3],
            "columns": COLUMNS,
            # One line per row: its number, kind and level, and any figure
            # outside its role's column.
            "rows": "4 G0\n5 I1\n6 T0 AMOUNT_COMBINED=H6",
        }
    ],
}


def value(amount: str, cell: str, **extra) -> dict:
    return {"state": "VALUE", "value": amount, "cell": cell, **extra}


def blank(cell: str) -> dict:
    return {"state": "BLANK", "value": None, "cell": cell}


def unavailable(cell: str, **extra) -> dict:
    return {"state": "UNAVAILABLE", "value": None, "cell": cell, **extra}


# --- the fake AI and the client ---------------------------------------------


class FakeAI:
    """Answers with what the test decides, and keeps every request. `answer`
    may be a function of the request (`async` when it waits)."""

    name = "fake"

    def __init__(
        self,
        answer=None,
        *,
        failure: Exception | None = None,
        model: str = "fake-structure-1",
    ):
        self.answer = answer
        self.failure = failure
        self.model = model
        self.requests = []

    async def generate(self, request):
        self.requests.append(request)
        if self.failure is not None:
            raise self.failure
        data = self.answer(request) if callable(self.answer) else self.answer
        if asyncio.iscoroutine(data):
            data = await data
        return StructuredReply(
            data=copy.deepcopy(data), usage=Usage(self.model, 1200, 340, 56)
        )


@pytest.fixture
def start(database, session_for, tmp_path):
    clients = []

    def open_client(
        answer=None,
        *,
        failure=None,
        allowed=True,
        signed_in=True,
        model="fake-structure-1",
        **settings,
    ):
        ai = FakeAI(answer, failure=failure, model=model)
        application = create_app(
            Settings(  # pyright: ignore[reportCallIssue]
                _env_file=None,
                upload_root=tmp_path / "runtime",
                extraction_external_allowed=allowed,
                **settings,
            ),
            database=database,
            spreadsheet_client=ai,
        )
        client = TestClient(application, base_url=HTTPS)
        client.__enter__()
        clients.append(client)
        if signed_in:
            session_for(client)
        return client, ai

    yield open_client
    for client in clients:
        client.__exit__(None, None, None)


def read(client, content: bytes, *, filename="OE Fiktif.xlsx", role="OE"):
    """As the frontend reads it: the workbook stored in parts, then named; or
    the refusal of the stored upload, whose checks are the reading's."""
    # Stored as a workbook; the reading checks the name it is given.
    stored_as = filename if filename.endswith((".xlsx", ".xlsm", ".xls")) else "OE.xlsx"
    named = name_file(client, content, filename=stored_as)
    if not isinstance(named, dict):
        return named
    return client.post(
        "/api/spreadsheet-readings",
        json={"filename": filename, "stored_file": named, "role": role},
    )


# --- the thin path ------------------------------------------------------------


def test_the_table_comes_back_with_every_figure_taken_from_its_cell(start):
    client, _ = start(ANSWER)

    response = read(client, workbook(RAB))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["document_kind"] == "OE"
    assert body["sheet_id"] == "RAB"
    assert body["sheets"] == [
        {
            "id": "RAB",
            "name": "RAB",
            # The kop: the text cells above the header row.
            "heading": ["OWNER ESTIMATE PEKERJAAN FIKTIF"],
            "warnings": [],
            "rows": [
                {
                    "id": "RAB:r4",
                    "sourceRow": 4,
                    "level": 0,
                    "number": "I",
                    "numberSource": {"cell": "A4", "position": "NO"},
                    "description": "PEKERJAAN PERSIAPAN",
                    "descriptionCells": ["B4"],
                    "descriptionUnavailable": False,
                    "kind": "CATEGORY",
                    "scope": "SPLIT",
                    "material": blank("G4"),
                    "services": blank("H4"),
                },
                {
                    "id": "RAB:r5",
                    "sourceRow": 5,
                    "parentId": "RAB:r4",
                    "level": 1,
                    "number": "1",
                    "numberSource": {"cell": "A5", "position": "NO"},
                    "description": "Mobilisasi alat",
                    "descriptionCells": ["B5"],
                    "descriptionUnavailable": False,
                    "kind": "ITEM",
                    "scope": "SPLIT",
                    "material": value("3000000", "G5", formula="C5*E5"),
                    "services": value("500001", "H5", formula="C5*F5"),
                    "unit": {"state": "VALUE", "value": "ls", "cell": "D5"},
                    "volume": value("2", "C5"),
                    "unitPrice": {
                        "material": value("1500000", "E5"),
                        "services": value("250000.5", "F5"),
                    },
                },
                {
                    "id": "RAB:r6",
                    "sourceRow": 6,
                    "level": 0,
                    "number": "",
                    "description": "TOTAL",
                    "descriptionCells": ["B6"],
                    "descriptionUnavailable": False,
                    "kind": "TOTAL",
                    "scope": "COMBINED",
                    "material": blank("G6"),
                    "services": value("3500001", "H6", formula="G5+H5"),
                    "combined": value("3500001", "H6", formula="G5+H5"),
                },
            ],
        }
    ]


# --- what goes to the AI --------------------------------------------------------

# cellXfs: 0 plain, 1 currency (custom Rp), 2 percent (built-in), 3 date
# (built-in), 4 plain with thousands (built-in 3), 5 date with an Indonesian
# locale, 6 currency with an Rp symbol.
STYLES = (
    '<numFmts count="3">'
    '<numFmt numFmtId="164" formatCode="&quot;Rp&quot;\\ #,##0.00"/>'
    '<numFmt numFmtId="165" formatCode="[$-421]dd\\ mmmm\\ yyyy"/>'
    '<numFmt numFmtId="166" formatCode="[$Rp-421]#,##0;[Red]-#,##0"/>'
    "</numFmts>"
    '<cellXfs count="7"><xf numFmtId="0"/><xf numFmtId="164"/><xf numFmtId="9"/>'
    '<xf numFmtId="14"/><xf numFmtId="3"/><xf numFmtId="165"/><xf numFmtId="166"/>'
    "</cellXfs>"
)


def sent(ai) -> dict:
    """The workbook as the AI received it."""
    (request,) = ai.requests
    return json.loads(request.content)


def test_every_row_that_holds_something_goes_out_and_nothing_else(start):
    formatted_tail = [row(r, f'<c r="A{r}" s="1"/>', style=1) for r in range(8, 2008)]
    rab = sheet(
        "RAB",
        row(
            2,
            text("A2", "Volume tanah"),
            number("B2", "87.114000000000004", style=4),
            '<c r="C2" s="1"/>',
            text("D2", "   "),
        ),
        row(
            3,
            number("A3", "1250000", style=1),
            number("B3", "0.11", style=2),
            number("C3", "46351", style=3),
            number("D3", "1.0000000000000002E+20"),
            number("E3", "46352", style=5),
            number("F3", "-3000", style=6),
        ),
        row(
            5,
            text("A5", "Baris tersembunyi"),
            number("B5", "2500000", formula="B3*2"),
            number("C5", None, formula="SUM(A1:A2)"),
            hidden=True,
        ),
        *formatted_tail,
        columns='<col min="3" max="16384" hidden="1"/>',
        merged=("A2:A3",),
    )
    rekap = sheet("Catatan", row(1, text("A1", "Lampiran")), state="hidden")
    client, ai = start(ANSWER | {"tables": []} | {"document_kind": "NOT_INPUT"})

    response = read(client, workbook(rab, rekap, styles=STYLES), filename="Uji.xlsx")

    assert response.status_code == 200, response.text
    assert sent(ai) == {
        "file": "Uji.xlsx",
        "sheets": [
            {
                "name": "RAB",
                "hidden_columns": ["C", "D", "E", "F"],
                "merged": ["A2:A3"],
                "rows": [
                    {
                        "row": 2,
                        "cells": {"A2": "Volume tanah", "B2": {"number": "87.114"}},
                    },
                    {
                        "row": 3,
                        "cells": {
                            "A3": {"number": "1250000", "format": "currency"},
                            "B3": {"number": "0.11", "format": "percent"},
                            "C3": {"number": "46351", "format": "date"},
                            "D3": {"number": "100000000000000000000"},
                            "E3": {"number": "46352", "format": "date"},
                            "F3": {"number": "-3000", "format": "currency"},
                        },
                    },
                    {
                        "row": 5,
                        "hidden": True,
                        "cells": {
                            "A5": "Baris tersembunyi",
                            "B5": {"number": "2500000", "formula": "B3*2"},
                            "C5": {"formula": "SUM(A1:A2)"},
                        },
                    },
                ],
            },
            {
                "name": "Catatan",
                "hidden": True,
                "rows": [{"row": 1, "cells": {"A1": "Lampiran"}}],
            },
        ],
    }
    assert response.json() == {
        "document_kind": "NOT_INPUT",
        "sheet_id": None,
        "sheets": [],
    }


# --- figures ----------------------------------------------------------------------


def item_rows(*rows: str) -> bytes:
    return workbook(
        sheet("RAB", HEADER, row(4, text("A4", "I"), text("B4", "PERSIAPAN")), *rows)
    )


LETTERS = {"GROUP": "G", "ITEM": "I", "DETAIL": "D"} | {
    kind: kind[0] for kind in ("SUBTOTAL", "TOTAL", "NOTE")
}


def lines(*rows) -> str:
    """A table's `rows` from (row, kind, parent[, (role, cell)…]), the level
    worked out from the parent."""
    levels: dict[int, int] = {}
    out = []
    for number, kind, parent, *cells in rows:
        levels[number] = 0 if parent is None else levels[parent] + 1
        pointed = "".join(f" {role}={cell}" for role, cell in cells)
        out.append(f"{number} {LETTERS[kind]}{levels[number]}{pointed}")
    return "\n".join(out)


def answer_for(*numbers: int) -> dict:
    return copy.deepcopy(ANSWER) | {
        "tables": [
            ANSWER["tables"][0]
            | {"rows": lines((4, "GROUP", None), *((n, "ITEM", 4) for n in numbers))}
        ]
    }


def rows_of(response) -> dict[int, dict]:
    assert response.status_code == 200, response.text
    (table,) = response.json()["sheets"]
    return {line["sourceRow"]: line for line in table["rows"]}


def test_figures_written_as_text_are_read_by_code_in_either_convention(start):
    client, _ = start(answer_for(5, 6))
    content = item_rows(
        row(
            5,
            text("B5", "Galian tanah"),
            text("C5", "1,5"),
            text("D5", "m3"),
            text("E5", "Rp 1.000.000,00"),
            text("F5", "1,250,000.50"),
            number("G5", "87.114000000000004"),
            text("H5", "IDR 2.500.000"),
        ),
        row(
            6,
            text("B6", "Urugan pasir"),
            text("C6", "1.2.3"),
            text("E6", "termasuk"),
            text("F6", "-"),
            number("G6", "-5"),
            number("H6", None, formula="C6*F6"),
        ),
    )

    rows = rows_of(read(client, content))

    assert rows[5]["volume"] == value("1.5", "C5")
    assert rows[5]["unitPrice"] == {
        "material": value("1000000", "E5"),
        "services": value("1250000.5", "F5"),
    }
    assert rows[5]["material"] == value("87.114", "G5")
    assert rows[5]["services"] == value("2500000", "H5")
    # Not one clear number: left for the Evaluator, never guessed.
    assert rows[6]["volume"] == unavailable("C6")
    assert rows[6]["unit"] == blank("D6")
    assert rows[6]["unitPrice"] == {
        "material": unavailable("E6"),
        "services": unavailable("F6"),
    }
    assert rows[6]["material"] == unavailable("G6")
    assert rows[6]["services"] == unavailable("H6", formula="C6*F6")


def empty_result(ref: str, formula: str) -> str:
    """A formula whose stored result is empty text, as Excel saves `=""`."""
    return f'<c r="{ref}" t="str"><f>{escape(formula)}</f><v></v></c>'


def test_a_formula_whose_stored_result_is_empty_is_read_as_blank(start):
    client, _ = start(answer_for(5, 6))
    content = item_rows(
        row(
            5,
            text("B5", "Mobilisasi"),
            number("C5", "1"),
            empty_result("D5", 'IF(Sumber!D5="","",Sumber!D5)'),
            empty_result("E5", 'IF(Sumber!E5="","",Sumber!E5)'),
            number("F5", "250000"),
            empty_result("G5", 'IF(E5="","",C5*E5)'),
            # No stored result at all: still not known.
            number("H5", None, formula="C5*F5"),
        ),
        row(6, text("A6", "2"), empty_result("B6", 'IF(Sumber!B6="","",Sumber!B6)')),
    )

    rows = rows_of(read(client, content))

    assert rows[5]["unit"] == blank("D5")
    assert rows[5]["unitPrice"]["material"] == blank("E5") | {
        "formula": 'IF(Sumber!E5="","",Sumber!E5)'
    }
    assert rows[5]["material"] == blank("G5") | {"formula": 'IF(E5="","",C5*E5)'}
    assert rows[5]["services"] == unavailable("H5", formula="C5*F5")
    # An empty Uraian, not an unreadable one.
    assert (rows[6]["description"], rows[6]["descriptionUnavailable"]) == ("", False)


# --- structure ------------------------------------------------------------------

OFFER = sheet(
    "Rincian",
    row(
        3,
        text("A3", "No."),
        text("B3", "Deskripsi"),
        text("D3", "Qty"),
        text("E3", "Satuan"),
        text("F3", "Harga"),
        text("G3", "Total"),
    ),
    row(4, text("A4", "A"), text("B4", "PEKERJAAN SIPIL")),
    row(
        5,
        text("A5", "1"),
        text("B5", "Bongkar paving"),
        number("D5", "10"),
        text("E5", "m2"),
        number("F5", "50000"),
        number("G5", "500000", formula="D5*F5"),
    ),
    row(6, text("A6", "-"), text("C6", "Termasuk angkut puing")),
    row(7, text("B7", "Catatan: harga sudah termasuk PPN")),
    row(8, text("B8", "*****")),
    row(9, text("F9", "JUMLAH"), number("G9", "500000", formula="SUM(G5:G8)")),
    row(10, text("B10", "Hormat kami,")),
)
OFFER_ANSWER = {
    "document_kind": "VENDOR_BID",
    "price_groups": 1,
    "summary_sheets": ["REKAP"],
    "tables": [
        {
            "sheet": "Rincian",
            "header_rows": [3],
            "columns": [
                {"column": "A", "role": "NUMBER"},
                {"column": "C", "role": "DESCRIPTION"},
                {"column": "B", "role": "DESCRIPTION"},
                {"column": "D", "role": "VOLUME"},
                {"column": "E", "role": "UNIT"},
                {"column": "F", "role": "UNIT_PRICE_COMBINED"},
                {"column": "G", "role": "AMOUNT_COMBINED"},
                {"column": "H", "role": "IGNORE"},
            ],
            # The headings (3) and the stars (8) are left out.
            "rows": "4 G0\n5 I1\n6 D2\n7 N0\n9 T0 DESCRIPTION=F9\n10 N0",
        },
        {
            "sheet": "Tambahan",
            "header_rows": [1],
            "columns": [
                {"column": "A", "role": "DESCRIPTION"},
                {"column": "B", "role": "AMOUNT_COMBINED"},
            ],
            "rows": "2 I0",
        },
    ],
}
EXTRA = sheet(
    "Tambahan",
    row(1, text("A1", "Uraian"), text("B1", "Jumlah")),
    row(2, text("A2", "Pekerjaan tambah"), number("B2", "75000")),
)
REKAP = sheet("REKAP", row(1, text("A1", "TOTAL"), number("B1", "575000")))


def test_one_price_column_is_read_as_harga_gabungan_with_its_tree(start):
    client, _ = start(OFFER_ANSWER)

    response = read(
        client,
        workbook(REKAP, OFFER, EXTRA),
        filename="Penawaran Fiktif.xlsx",
        role="VENDOR_BID",
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["document_kind"] == "VENDOR_BID"
    assert body["sheet_id"] == "Rincian"
    assert [table["id"] for table in body["sheets"]] == ["Rincian", "Tambahan"]
    rows = body["sheets"][0]["rows"]
    # The signature (10), below the table, is left out; the note (7) in it is not.
    assert [line["sourceRow"] for line in rows] == [4, 5, 6, 7, 9]
    group, item, detail, note, total = rows
    assert group == {
        "id": "Rincian:r4",
        "sourceRow": 4,
        "level": 0,
        "number": "A",
        "numberSource": {"cell": "A4", "position": "NO"},
        "description": "PEKERJAAN SIPIL",
        "descriptionCells": ["B4"],
        "descriptionUnavailable": False,
        "kind": "CATEGORY",
        "scope": "COMBINED",
        "material": blank("G4"),
        "services": blank("G4"),
        "combined": blank("G4"),
    }
    shown = ("parentId", "level", "kind", "scope", "combined", "unit", "volume")
    assert {key: item[key] for key in shown} == {
        "parentId": "Rincian:r4",
        "level": 1,
        "kind": "ITEM",
        "scope": "COMBINED",
        "combined": value("500000", "G5", formula="D5*F5"),
        "unit": {"state": "VALUE", "value": "m2", "cell": "E5"},
        "volume": value("10", "D5"),
    }
    assert "unitPrice" not in item
    assert detail == {
        "id": "Rincian:r6",
        "sourceRow": 6,
        "parentId": "Rincian:r5",
        "level": 2,
        "number": "",
        "bullet": {"value": "-", "cell": "A6"},
        "description": "Termasuk angkut puing",
        "descriptionCells": ["C6"],
        "descriptionUnavailable": False,
        "kind": "NOTE",
        "scope": "COMBINED",
        "material": blank("G6"),
        "services": blank("G6"),
        "combined": blank("G6"),
        "unit": blank("E6"),
        "volume": blank("D6"),
    }
    assert (note["kind"], note["scope"], note["level"], note.get("parentId")) == (
        "NOTE",
        "NONE",
        0,
        None,
    )
    assert "combined" not in note
    assert total == {
        "id": "Rincian:r9",
        "sourceRow": 9,
        "level": 0,
        "number": "",
        "description": "JUMLAH",
        "descriptionCells": ["F9"],
        "descriptionUnavailable": False,
        "kind": "TOTAL",
        "scope": "COMBINED",
        "material": blank("G9"),
        "services": blank("G9"),
        "combined": value("500000", "G9", formula="SUM(G5:G8)"),
    }


# A Kelompok with a sub-Kelompok, two Item Pekerjaan, a Keterangan under the
# first, the subtotal of the Kelompok and the grand total.
def nested() -> tuple[str, ...]:
    return (
        row(4, text("A4", "I"), text("B4", "PEKERJAAN SIPIL")),
        row(5, text("A5", "A"), text("B5", "Persiapan")),
        priced(6, "1", "Pagar sementara", "1000"),
        row(7, text("A7", "-"), text("B7", "Seng gelombang")),
        priced(8, "2", "Papan nama", "2000"),
        row(9, text("B9", "SUB TOTAL I"), number("H9", "3000")),
        row(10, text("B10", "TOTAL"), number("H10", "3000")),
    )


@pytest.mark.parametrize(
    "lines",
    [
        # As asked: a Keterangan and a subtotal one level below their owner.
        "4 G0\n5 G1\n6 I2\n7 D3\n8 I2\n9 S1\n10 T0",
        # At their owner's level, as some answers write them.
        "4 G0\n5 G1\n6 I2\n7 D2\n8 I2\n9 S0\n10 T0",
    ],
    ids=["one level below", "at the owner's level"],
)
def test_a_keterangan_and_a_subtotal_hang_under_their_owner_either_way(start, lines):
    answer = copy.deepcopy(ANSWER)
    answer["tables"][0]["rows"] = lines
    client, _ = start(answer)

    response = read(client, workbook(sheet("RAB", HEADER, *nested())))

    rows = rows_of(response)
    tree = {n: (line.get("parentId"), line["level"]) for n, line in rows.items()}
    assert tree == {
        4: (None, 0),
        5: ("RAB:r4", 1),
        6: ("RAB:r5", 2),
        7: ("RAB:r6", 3),
        8: ("RAB:r5", 2),
        9: ("RAB:r4", 1),
        10: (None, 0),
    }
    # The subtotal is its Kelompok's, and it adds up.
    assert not any(line.get("checks") for line in rows.values())
    assert response.json()["sheets"][0]["warnings"] == []


@pytest.mark.parametrize(
    "lines,tree",
    [
        # Written as asked (6 is one level below its Item): the Keterangan of
        # the Kelompok after its items (8) stays the Kelompok's.
        (
            "4 G0\n5 I1\n6 D2\n7 I1\n8 D1",
            {
                4: (None, 0),
                5: ("RAB:r4", 1),
                6: ("RAB:r5", 2),
                7: ("RAB:r4", 1),
                8: ("RAB:r4", 1),
            },
        ),
        # No Keterangan, and the subtotal written beside its Kelompok: a
        # subtotal is a Kelompok's (a grand total is a T).
        (
            "4 G0\n5 I1\n7 I1\n8 S0",
            {4: (None, 0), 5: ("RAB:r4", 1), 7: ("RAB:r4", 1), 8: ("RAB:r4", 1)},
        ),
    ],
    ids=["keterangan of the kelompok", "subtotal beside, no keterangan"],
)
def test_levels_as_written_are_kept_unless_the_table_writes_them_beside(
    start, lines, tree
):
    answer = copy.deepcopy(ANSWER)
    answer["tables"][0]["rows"] = lines
    client, _ = start(answer)
    content = item_rows(
        priced(5, "1", "Mobilisasi", "1000"),
        row(6, text("A6", "-"), text("B6", "Termasuk demobilisasi")),
        priced(7, "2", "Direksi keet", "2000"),
        row(8, text("B8", "Sub total persiapan"), number("H8", "3000")),
    )

    rows = rows_of(read(client, content))

    assert {n: (r.get("parentId"), r["level"]) for n, r in rows.items()} == tree


def two_groups(*totals: tuple[int, str, str]) -> bytes:
    """Two Kelompok, each with a Keterangan written below its first Item
    Pekerjaan (I sums to 3000, II to 4000), and total rows (row, text,
    amount)."""
    return item_rows(
        priced(5, "1", "Mobilisasi", "1000"),
        row(6, text("A6", "-"), text("B6", "Termasuk demobilisasi")),
        priced(7, "2", "Direksi keet", "2000"),
        row(9, text("A9", "II"), text("B9", "PEKERJAAN TANAH")),
        priced(10, "1", "Galian", "4000"),
        row(11, text("A11", "-"), text("B11", "Kedalaman 1 m")),
        *(
            row(r, text(f"B{r}", label), number(f"H{r}", amount))
            for r, label, amount in totals
        ),
    )


@pytest.mark.parametrize(
    "totals,lines,tree",
    [
        # Each Kelompok's subtotal written at the top level after it, the
        # Keterangan below their Item: the subtotals are their Kelompok's.
        (
            [
                (8, "Sub total I", "3000"),
                (12, "Sub total II", "4000"),
                (13, "TOTAL", "7000"),
            ],
            "4 G0\n5 I1\n6 D2\n7 I1\n8 S0\n9 G0\n10 I1\n11 D2\n12 S0\n13 T0",
            {8: ("RAB:r4", 1), 12: ("RAB:r9", 1), 13: (None, 0)},
        ),
        # The same, each subtotal read as one figure (Harga Gabungan).
        (
            [(8, "Sub total I", "3000"), (12, "Sub total II", "4000")],
            "4 G0\n5 I1\n6 D2\n7 I1\n8 S0 AMOUNT_COMBINED=H8\n9 G0\n10 I1\n11 D2"
            "\n12 S0 AMOUNT_COMBINED=H12",
            {8: ("RAB:r4", 1), 12: ("RAB:r9", 1)},
        ),
        # A subtotal of the whole table stays at the top level.
        (
            [(12, "JUMLAH", "7000")],
            "4 G0\n5 I1\n6 D2\n7 I1\n9 G0\n10 I1\n11 D2\n12 S0",
            {12: (None, 0)},
        ),
    ],
    ids=[
        "subtotal of its kelompok",
        "subtotal as one figure",
        "subtotal of the whole table",
    ],
)
def test_a_top_level_subtotal_hangs_under_the_open_kelompok_it_sums(
    start, totals, lines, tree
):
    answer = copy.deepcopy(ANSWER)
    answer["tables"][0]["rows"] = lines
    client, _ = start(answer)

    response = read(client, two_groups(*totals))

    rows = rows_of(response)
    assert {n: (rows[n].get("parentId"), rows[n]["level"]) for n in tree} == tree
    assert not any(line.get("checks") for line in rows.values())
    assert response.json()["sheets"][0]["warnings"] == []


def test_numbers_in_several_columns_are_read_from_the_first_that_holds_one(start):
    answer = copy.deepcopy(ANSWER)
    # Kelompok numbers in A, Item numbers one column right, in B; the
    # description in C.
    answer["tables"][0]["columns"] = [
        {"column": "A", "role": "NUMBER"},
        {"column": "B", "role": "NUMBER"},
        {"column": "C", "role": "DESCRIPTION"},
        {"column": "D", "role": "AMOUNT_COMBINED"},
    ]
    answer["tables"][0]["header_rows"] = [1]
    answer["tables"][0]["rows"] = "2 G0\n3 I1\n4 I1\n5 G0\n6 I1"
    client, _ = start(answer)
    content = workbook(
        sheet(
            "RAB",
            row(1, text("A1", "No"), text("C1", "Uraian"), text("D1", "Jumlah")),
            row(2, text("A2", "I"), text("C2", "SIPIL")),
            row(3, text("B3", "1"), text("C3", "Galian"), number("D3", "100")),
            row(4, text("B4", "2"), text("C4", "Urugan"), number("D4", "200")),
            row(5, text("A5", "II"), text("C5", "MEKANIKAL")),
            row(6, text("B6", "1"), text("C6", "Pompa"), number("D6", "300")),
        )
    )

    rows = rows_of(read(client, content))

    assert {n: (r["number"], r["numberSource"]["cell"]) for n, r in rows.items()} == {
        2: ("I", "A2"),
        3: ("1", "B3"),
        4: ("2", "B4"),
        5: ("II", "A5"),
        6: ("1", "B6"),
    }
    # In order within each Kelompok.
    codes = [c["code"] for line in rows.values() for c in line.get("checks", [])]
    assert "NUMBER_ORDER" not in codes


TITLE = (
    "PEMERIKSAAN AKHIR, UJI FUNGSI, SERAH TERIMA PERTAMA, DAN PENYERAHAN "
    "DOKUMEN GAMBAR TERPASANG SERTA BUKU PETUNJUK"
)


def test_a_title_merged_over_the_number_column_is_no_number(start):
    answer = copy.deepcopy(ANSWER)
    answer["tables"][0]["columns"] = [
        {"column": "A", "role": "NUMBER"},
        {"column": "B", "role": "NUMBER"},
        {"column": "C", "role": "DESCRIPTION"},
        {"column": "D", "role": "AMOUNT_COMBINED"},
    ]
    answer["tables"][0]["header_rows"] = [1]
    answer["tables"][0]["rows"] = "2 G0\n3 G1 DESCRIPTION=B3\n4 I2\n5 I2"
    client, _ = start(answer)
    content = workbook(
        sheet(
            "RAB",
            row(1, text("A1", "No"), text("C1", "Uraian"), text("D1", "Jumlah")),
            row(2, text("A2", "V"), text("C2", "PEKERJAAN AKHIR")),
            # The title is written from the second number column, merged over
            # the description, and is longer than any number kept.
            row(3, text("B3", TITLE)),
            row(4, text("B4", "5.1"), text("C4", "Uji tekan"), number("D4", "100")),
            row(5, text("B5", "5.2"), text("C5", "Uji kebocoran"), number("D5", "200")),
            merged=("B3:C3",),
        )
    )

    rows = rows_of(read(client, content))

    assert rows[3]["description"] == TITLE
    assert rows[3]["number"] == "" and "numberSource" not in rows[3]
    assert (rows[2]["number"], rows[4]["number"], rows[5]["number"]) == (
        "V",
        "5.1",
        "5.2",
    )


def test_a_number_in_the_first_description_column_of_a_deeper_row_is_its_number(
    start,
):
    # One column holds the description of shallow rows and the number of deeper
    # ones; the AI may give it the DESCRIPTION role. The number stays a number,
    # as it does when the same column is given the NUMBER role.
    answer = copy.deepcopy(ANSWER)
    answer["tables"][0]["columns"] = [
        {"column": "A", "role": "NUMBER"},
        {"column": "B", "role": "DESCRIPTION"},
        {"column": "C", "role": "DESCRIPTION"},
        {"column": "D", "role": "AMOUNT_COMBINED"},
    ]
    answer["tables"][0]["header_rows"] = [1]
    answer["tables"][0]["rows"] = "2 G0\n3 G1\n4 G2\n5 I3\n6 I3"
    client, _ = start(answer)
    content = workbook(
        sheet(
            "RAB",
            row(1, text("A1", "No"), text("B1", "Uraian"), text("D1", "Jumlah")),
            row(2, text("A2", "I"), text("B2", "PEKERJAAN SIPIL")),
            row(3, text("A3", "1.1"), text("B3", "Pekerjaan Gudang")),
            row(4, text("B4", "1.1.1"), text("C4", "Pekerjaan Pondasi")),
            row(5, text("B5", "1.1.1.1"), text("C5", "Galian"), number("D5", "100")),
            row(6, text("B6", "1.1.1.2"), text("C6", "Urugan"), number("D6", "200")),
        )
    )

    rows = rows_of(read(client, content))

    assert {
        n: (r["number"], r.get("numberSource"), r["description"], r["descriptionCells"])
        for n, r in rows.items()
    } == {
        2: ("I", {"cell": "A2", "position": "NO"}, "PEKERJAAN SIPIL", ["B2"]),
        3: ("1.1", {"cell": "A3", "position": "NO"}, "Pekerjaan Gudang", ["B3"]),
        4: ("1.1.1", {"cell": "B4", "position": "CHILD"}, "Pekerjaan Pondasi", ["C4"]),
        5: ("1.1.1.1", {"cell": "B5", "position": "CHILD"}, "Galian", ["C5"]),
        6: ("1.1.1.2", {"cell": "B6", "position": "CHILD"}, "Urugan", ["C6"]),
    }


@pytest.mark.parametrize(
    "first,rest,description",
    [
        # Words that read like roman numerals are words.
        ("CV", "Contoh Jaya", "CV Contoh Jaya"),
        ("mm", "Pipa baja", "mm Pipa baja"),
        # A plain count is no number of the tree.
        ("2", "unit pompa", "2 unit pompa"),
        # A number with no more description is the description.
        ("1.2", None, "1.2"),
    ],
    ids=["upper-case word", "lower-case unit", "plain count", "number alone"],
)
def test_text_that_is_no_deeper_number_stays_in_the_description(
    start, first, rest, description
):
    answer = copy.deepcopy(ANSWER)
    answer["tables"][0]["columns"] = [
        {"column": "A", "role": "NUMBER"},
        {"column": "B", "role": "DESCRIPTION"},
        {"column": "C", "role": "DESCRIPTION"},
        {"column": "D", "role": "AMOUNT_COMBINED"},
    ]
    answer["tables"][0]["header_rows"] = [1]
    answer["tables"][0]["rows"] = "2 G0\n3 I1"
    client, _ = start(answer)
    cells = [text("B3", first), number("D3", "100")]
    if rest is not None:
        cells.insert(1, text("C3", rest))
    content = workbook(
        sheet(
            "RAB",
            row(1, text("A1", "No"), text("B1", "Uraian"), text("D1", "Jumlah")),
            row(2, text("A2", "I"), text("B2", "PERSIAPAN")),
            row(3, *cells),
        )
    )

    line = rows_of(read(client, content))[3]

    assert (line["number"], line["description"]) == ("", description)
    assert "numberSource" not in line and "bullet" not in line


def test_a_dash_in_the_first_description_column_is_a_bullet(start):
    # The column that describes shallow rows marks the Keterangan under an
    # Item with "-"; the AI gave it to the description.
    answer = copy.deepcopy(ANSWER)
    answer["tables"][0]["columns"] = [
        {"column": "A", "role": "NUMBER"},
        {"column": "B", "role": "DESCRIPTION"},
        {"column": "C", "role": "DESCRIPTION"},
        {"column": "D", "role": "AMOUNT_COMBINED"},
    ]
    answer["tables"][0]["header_rows"] = [1]
    answer["tables"][0]["rows"] = "2 G0\n3 I1\n4 D2"
    client, _ = start(answer)
    content = workbook(
        sheet(
            "RAB",
            row(1, text("A1", "No"), text("B1", "Uraian"), text("D1", "Jumlah")),
            row(2, text("A2", "I"), text("B2", "PERSIAPAN")),
            row(3, text("A3", "1.1"), text("B3", "Manajemen"), number("D3", "100")),
            row(4, text("B4", "-"), text("C4", "Tenaga ahli")),
        )
    )

    line = rows_of(read(client, content))[4]

    assert (line["number"], line.get("bullet"), line["description"]) == (
        "",
        {"value": "-", "cell": "B4"},
        "Tenaga ahli",
    )
    assert line["descriptionCells"] == ["C4"] and "numberSource" not in line


def test_text_right_of_the_description_columns_is_description(start):
    # The specification under an Item goes on in columns only its own rows
    # write in, and the AI gave them no role. Their text is the description;
    # a number there is not, also one written as text, and neither is a
    # column the AI ignored. The
    # Keterangan sit above the last Item, inside the table.
    answer = copy.deepcopy(ANSWER)
    answer["tables"][0]["columns"] = [
        {"column": "A", "role": "NUMBER"},
        {"column": "B", "role": "DESCRIPTION"},
        {"column": "C", "role": "DESCRIPTION"},
        {"column": "F", "role": "IGNORE"},
        {"column": "G", "role": "AMOUNT_COMBINED"},
    ]
    answer["tables"][0]["header_rows"] = [1]
    answer["tables"][0]["rows"] = "2 G0\n3 I1\n4 N2\n5 N2\n6 N2\n7 I1"
    client, _ = start(answer)
    content = workbook(
        sheet(
            "RAB",
            row(1, text("A1", "No"), text("B1", "Uraian"), text("G1", "Jumlah")),
            row(2, text("A2", "B"), text("B2", "PENANGKAL PETIR")),
            row(
                3, text("A3", "1.1"), text("B3", "Penangkal Petir"), number("G3", "100")
            ),
            row(
                4,
                text("C4", "Type"),
                text("D4", ":"),
                text("E4", "Konvensional"),
                text("F4", "catatan"),
            ),
            row(5, text("E5", "Pipa galvanis 3/4")),
            row(6, text("C6", "Tebal"), number("D6", "0.1"), text("E6", "1.000")),
            row(7, text("A7", "1.2"), text("B7", "Sertifikasi"), number("G7", "50")),
        )
    )

    rows = rows_of(read(client, content))

    assert {
        n: (rows[n]["description"], rows[n]["descriptionCells"]) for n in (4, 5, 6)
    } == {
        4: ("Type : Konvensional", ["C4", "D4", "E4"]),
        5: ("Pipa galvanis 3/4", ["E5"]),
        6: ("Tebal", ["C6"]),
    }
    assert not any(rows[n]["descriptionUnavailable"] for n in (4, 5, 6))


def test_text_past_the_last_column_with_a_role_is_no_description(start):
    # With no column given a role to its right, the description columns end
    # where the AI said.
    answer = copy.deepcopy(ANSWER)
    answer["tables"][0]["columns"] = [
        {"column": "A", "role": "NUMBER"},
        {"column": "B", "role": "AMOUNT_COMBINED"},
        {"column": "C", "role": "DESCRIPTION"},
    ]
    answer["tables"][0]["header_rows"] = [1]
    answer["tables"][0]["rows"] = "2 I0"
    client, _ = start(answer)
    content = workbook(
        sheet(
            "RAB",
            row(1, text("A1", "No"), text("B1", "Jumlah"), text("C1", "Uraian")),
            row(
                2,
                text("A2", "1"),
                number("B2", "100"),
                text("C2", "Galian"),
                text("D2", "dibayar termin"),
            ),
        )
    )

    line = rows_of(read(client, content))[2]

    assert (line["description"], line["descriptionCells"]) == ("Galian", ["C2"])


def test_a_figure_role_given_to_two_columns_is_read_from_the_left_one(start):
    answer = copy.deepcopy(ANSWER)
    # Volume in C and again in I: the reading goes on with C, and labels the
    # rows where I says otherwise.
    answer["tables"][0]["columns"] = COLUMNS + [{"column": "I", "role": "VOLUME"}]
    answer["tables"][0]["rows"] = "4 G0\n5 I1\n6 I1\n7 I1"
    client, _ = start(answer)
    content = workbook(
        sheet(
            "RAB",
            HEADER,
            # A Kelompok has no Volume of its own: I says nothing for it.
            row(4, text("A4", "I"), text("B4", "PERSIAPAN"), number("I4", "9")),
            # The same volume in both.
            priced(5, "1", "Mobilisasi", "1000", number("I5", "1")),
            # Another volume in I.
            priced(6, "2", "Direksi keet", "2000", number("I6", "3")),
            # Nothing in I.
            priced(7, "3", "Papan nama", "3000"),
        )
    )

    rows = rows_of(read(client, content))

    assert [rows[n]["volume"] for n in (5, 6, 7)] == [
        value("1", "C5"),
        value("1", "C6"),
        value("1", "C7"),
    ]
    assert rows[6]["checks"] == [
        {"code": "REPEATED_COLUMN", "reason": "Dua kolom Volume berbeda"}
    ]
    assert all("checks" not in rows[n] for n in (4, 5, 7))


def test_each_row_hangs_under_the_nearest_group_or_item_one_level_up(start):
    answer = copy.deepcopy(ANSWER)
    # 6 is a note between two items; 8 says level 3 right under an item at 1;
    # 9 is a new Kelompok Pekerjaan, which closes the one before.
    answer["tables"][0]["rows"] = "4 G0\n5 I1\n6 N0\n7 I1\n8 D3\n9 G0\n10 I1"
    client, _ = start(answer)
    content = item_rows(
        row(5, text("A5", "1"), text("B5", "Mobilisasi")),
        row(6, text("B6", "Catatan: harga termasuk PPN")),
        row(7, text("A7", "2"), text("B7", "Pagar sementara")),
        row(8, text("A8", "-"), text("B8", "Seng gelombang")),
        row(9, text("A9", "II"), text("B9", "PEKERJAAN TANAH")),
        row(10, text("A10", "1"), text("B10", "Galian")),
    )

    rows = rows_of(read(client, content))

    tree = {n: (line.get("parentId"), line["level"]) for n, line in rows.items()}
    assert tree == {
        4: (None, 0),
        5: ("RAB:r4", 1),
        6: (None, 0),
        7: ("RAB:r4", 1),
        8: ("RAB:r7", 2),
        9: (None, 0),
        10: ("RAB:r9", 1),
    }


def detail_sheet(name: str, *rows: str) -> dict:
    """A detail table whose heading "Uraian" is merged over B to D, the
    description columns that move right with depth."""
    heading = row(
        3,
        text("A3", "No"),
        text("B3", "Uraian"),
        text("E3", "Vol"),
        text("F3", "Sat"),
        text("G3", "Jumlah"),
    )
    return sheet(name, heading, *rows, merged=("B3:D3",))


# Two levels deep: nothing is written in D.
CIVIL = detail_sheet(
    "SIPIL",
    row(4, text("A4", "I"), text("B4", "PEKERJAAN TANAH")),
    row(
        5,
        text("A5", "1"),
        text("C5", "Galian tanah"),
        number("E5", "12"),
        text("F5", "m3"),
        number("G5", "600000"),
    ),
)
# Three levels deep: the cable is written in D.
ELECTRICAL = detail_sheet(
    "ELEKTRIKAL",
    row(4, text("A4", "I"), text("B4", "INSTALASI")),
    row(5, text("A5", "1"), text("C5", "Panel distribusi")),
    row(
        6,
        text("A6", "a"),
        text("D6", "Kabel NYY"),
        number("E6", "40"),
        text("F6", "m"),
        number("G6", "2000000"),
    ),
)
# The same columns for both tables, as one heading reads in both sheets.
DETAIL_COLUMNS = [
    {"column": "A", "role": "NUMBER"},
    {"column": "B", "role": "DESCRIPTION"},
    {"column": "C", "role": "DESCRIPTION"},
    {"column": "D", "role": "DESCRIPTION"},
    {"column": "E", "role": "VOLUME"},
    {"column": "F", "role": "UNIT"},
    {"column": "G", "role": "AMOUNT_COMBINED"},
]
# Each table's sum, and both: 600.000 + 2.000.000 = 2.600.000.
SUMMARY = sheet(
    "REKAPITULASI",
    row(1, text("A1", "PEKERJAAN SIPIL"), number("B1", "600000")),
    row(2, text("A2", "PEKERJAAN ELEKTRIKAL"), number("B2", "2000000")),
    row(3, text("A3", "TOTAL"), number("B3", "2600000")),
)
TWO_TABLES = {
    "document_kind": "OE",
    "price_groups": 1,
    "summary_sheets": ["REKAPITULASI"],
    "tables": [
        {
            "sheet": "SIPIL",
            "header_rows": [3],
            "columns": DETAIL_COLUMNS,
            "rows": "4 G0\n5 I1",
        },
        {
            "sheet": "ELEKTRIKAL",
            "header_rows": [3],
            "columns": DETAIL_COLUMNS,
            "rows": "4 G0\n5 G1\n6 I2",
        },
    ],
}


def test_two_detail_tables_are_read_each_with_its_own_tree(start):
    client, _ = start(TWO_TABLES)

    response = read(client, workbook(SUMMARY, CIVIL, ELECTRICAL))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["sheet_id"] == "SIPIL"
    assert [table["id"] for table in body["sheets"]] == ["SIPIL", "ELEKTRIKAL"]
    shown = ("id", "parentId", "level", "description", "descriptionCells")
    trees = {
        table["id"]: [tuple(line.get(key) for key in shown) for line in table["rows"]]
        for table in body["sheets"]
    }
    assert trees == {
        "SIPIL": [
            ("SIPIL:r4", None, 0, "PEKERJAAN TANAH", ["B4"]),
            ("SIPIL:r5", "SIPIL:r4", 1, "Galian tanah", ["C5"]),
        ],
        "ELEKTRIKAL": [
            ("ELEKTRIKAL:r4", None, 0, "INSTALASI", ["B4"]),
            ("ELEKTRIKAL:r5", "ELEKTRIKAL:r4", 1, "Panel distribusi", ["C5"]),
            ("ELEKTRIKAL:r6", "ELEKTRIKAL:r5", 2, "Kabel NYY", ["D6"]),
        ],
    }
    civil, electrical = body["sheets"]
    assert civil["rows"][1]["combined"] == value("600000", "G5")
    assert electrical["rows"][2]["combined"] == value("2000000", "G6")
    assert [t["warnings"] for t in body["sheets"]] == [[], []]
    assert not any("checks" in line for t in body["sheets"] for line in t["rows"])


def test_a_table_described_only_by_a_column_that_holds_nothing_is_not_used(
    start, caplog
):
    answer = copy.deepcopy(TWO_TABLES)
    civil = answer["tables"][0]
    civil["columns"] = [c for c in civil["columns"] if c["column"] not in ("B", "C")]
    client, _ = start(answer)

    with caplog.at_level("INFO", logger="app.extraction"):
        response = read(client, workbook(SUMMARY, CIVIL, ELECTRICAL))

    assert response.status_code == 503
    assert "code=INVALID_ANSWER reason=NO_DESCRIPTION_COLUMN" in caplog.text


# --- answers that cannot be used ---------------------------------------------------


def broken(change) -> dict:
    answer = copy.deepcopy(ANSWER)
    change(answer, answer["tables"][0])
    return answer


def _set(target, key, item):
    target[key] = item


def _rows(text):
    return lambda a, t: _set(t, "rows", text)


# Each broken answer, with the reason the log names.
BROKEN = {
    "not an object": ("ANSWER", lambda a, t: a.clear()),
    "an unknown document kind": (
        "DOCUMENT_KIND",
        lambda a, t: _set(a, "document_kind", "FORM_A5"),
    ),
    "a sheet that is not there": ("UNKNOWN_SHEET", lambda a, t: _set(t, "sheet", "X")),
    "no table for an OE": ("NO_TABLE", lambda a, t: _set(a, "tables", [])),
    "the same sheet twice": (
        "SHEET_REPEATED",
        lambda a, t: a["tables"].append(copy.deepcopy(t)),
    ),
    "an unknown summary sheet": (
        "SUMMARY_SHEET",
        lambda a, t: _set(a, "summary_sheets", ["X"]),
    ),
    "a header row that is empty": (
        "HEADER_ROW",
        lambda a, t: _set(t, "header_rows", [2]),
    ),
    "a column given twice": (
        "COLUMN_REPEATED",
        lambda a, t: t["columns"].append({"column": "H", "role": "IGNORE"}),
    ),
    "no description column": (
        "NO_DESCRIPTION_COLUMN",
        lambda a, t: _set(t, "columns", COLUMNS[2:]),
    ),
    "a description column outside the sheet": (
        "COLUMN_NOT_IN_SHEET",
        lambda a, t: t["columns"].append({"column": "ZZ", "role": "DESCRIPTION"}),
    ),
    "rows that are not text": ("ROWS", _rows([{"row": 4, "kind": "GROUP"}])),
    "a line in another form": ("LINE", _rows("4 G0\n5 ITEM 4")),
    "a line without its level": ("LINE", _rows("4 G0\n5 I")),
    "an unknown row kind": ("ROW_KIND", _rows("4 G0\n5 H1")),
    "no row at all": ("EMPTY_TABLE", _rows("\n")),
    "a row that is empty in the sheet": ("ROW_NOT_IN_SHEET", _rows("4 G0\n7 N0")),
    "a row named twice": ("ROW_REPEATED", _rows("4 G0\n5 I1\n5 D2")),
    "a figure cell that is not there": (
        "CELL_NOT_IN_SHEET",
        _rows("4 G0\n5 I1\n6 T0 AMOUNT_COMBINED=Z6"),
    ),
    "a figure cell holding words": (
        "CELL_NOT_A_NUMBER",
        _rows("4 G0\n5 I1\n6 T0 AMOUNT_COMBINED=B6"),
    ),
    "a figure cell written in lower case": (
        "CELL_NOT_IN_SHEET",
        _rows("4 G0\n5 I1\n6 T0 AMOUNT_COMBINED=h6"),
    ),
    "an unknown cell role": (
        "CELL_ROLE role=TOTAL",
        _rows("4 G0\n5 I1\n6 T0 TOTAL=H6"),
    ),
    "one role twice in a row": (
        "CELL_REPEATED",
        _rows("4 G0\n5 I1\n6 T0 AMOUNT_COMBINED=H6 AMOUNT_COMBINED=H6"),
    ),
    "a figure cell whose formula gives words": (
        "CELL_NOT_A_NUMBER",
        _rows("4 G0\n5 I1\n6 T0 AMOUNT_COMBINED=C6"),
    ),
    "a figure column with nothing in it": (
        "COLUMN_NOT_IN_SHEET",
        lambda a, t: t["columns"].append({"column": "ZZ", "role": "AMOUNT_COMBINED"}),
    ),
}


@pytest.mark.parametrize("reason,change", BROKEN.values(), ids=BROKEN.keys())
def test_an_answer_that_fails_a_check_is_not_used(start, reason, change, caplog):
    client, _ = start(broken(change))

    with caplog.at_level("INFO", logger="app.extraction"):
        response = read(client, workbook(RAB))

    assert response.status_code == 503
    assert code(response) == "SPREADSHEET_NOT_READ"
    (line,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("SPREADSHEET")
    ]
    assert line.startswith("SPREADSHEET_READ_FAILED provider=fake")
    assert line.endswith(f" code=INVALID_ANSWER reason={reason}")
    assert "input_tokens=1200 output_tokens=340 thinking_tokens=56" in line


def test_a_heading_row_named_that_holds_nothing_is_left_out(start):
    # A heading merged over rows 2-3 holds its text in row 3 only.
    client, _ = start(broken(lambda a, t: _set(t, "header_rows", [2, 3])))

    response = read(client, workbook(RAB))

    assert sorted(rows_of(response)) == [4, 5, 6]


@pytest.mark.parametrize("pointer", ["NUMBER=A5", "UNIT=D5", "IGNORE=B5"])
def test_a_line_pointing_a_number_unit_or_ignored_cell_is_read_from_the_columns(
    start, pointer
):
    # Only figures and the description are pointed to per row; the number and
    # the unit are read from their columns either way.
    rows = f"4 G0\n5 I1 {pointer}\n6 T0 AMOUNT_COMBINED=H6"
    client, _ = start(broken(_rows(rows)))

    response = read(client, workbook(RAB))

    item = rows_of(response)[5]
    assert item["number"] == "1"
    assert item["unit"] == value("ls", "D5")
    assert item["description"] == "Mobilisasi alat"


@pytest.mark.parametrize(
    "failure,logged",
    [
        (ExtractionFailed("PROVIDER_UNAVAILABLE"), "code=PROVIDER_UNAVAILABLE"),
        (ExtractionFailed("INVALID_EXTRACTION"), "code=INVALID_EXTRACTION"),
        (RuntimeError("Mobilisasi alat 1500000"), "code=PROVIDER_ERROR"),
    ],
)
def test_an_ai_that_fails_leaves_the_file_unread(start, failure, logged, caplog):
    client, ai = start(failure=failure)

    with caplog.at_level("INFO", logger="app.extraction"):
        response = read(client, workbook(RAB))

    assert response.status_code == 503
    assert code(response) == "SPREADSHEET_NOT_READ"
    assert len(ai.requests) == 1
    (line,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("SPREADSHEET")
    ]
    assert logged in line
    assert "Mobilisasi" not in caplog.text and "1500000" not in caplog.text


# --- a long sheet, read in parts ---------------------------------------------------


def priced(r: int, no: str, description: str, amount: str, *more: str) -> str:
    """An Item Pekerjaan of one ls, priced on the Jasa side only, and `more`
    cells after."""
    return row(
        r,
        text(f"A{r}", no),
        text(f"B{r}", description),
        number(f"C{r}", "1"),
        text(f"D{r}", "ls"),
        number(f"F{r}", amount),
        number(f"H{r}", amount),
        *more,
    )


def priced_cells(r: int, no: str, description: str, amount: str) -> dict:
    """The cells of `priced` as the AI receives them."""
    return {
        f"A{r}": no,
        f"B{r}": description,
        f"C{r}": {"number": "1"},
        f"D{r}": "ls",
        f"F{r}": {"number": amount},
        f"H{r}": {"number": amount},
    }


# Twelve rows that hold something: in parts of four, the first request shows
# 1, 3, 4 and 5, and two parts follow, 6–9 and 10–13.
LONG = sheet(
    "RAB",
    row(1, text("A1", "OWNER ESTIMATE PEKERJAAN FIKTIF")),
    HEADER,
    row(4, text("A4", "I"), text("B4", "PERSIAPAN")),
    priced(5, "1", "Mobilisasi", "1000"),
    row(6, text("A6", "-"), text("B6", "Termasuk demobilisasi")),
    priced(7, "2", "Direksi keet", "2000"),
    row(8, text("A8", "II"), text("B8", "TANAH")),
    priced(9, "1", "Galian", "3000"),
    priced(10, "2", "Urugan", "4000"),
    row(11, text("A11", "-"), text("B11", "Pasir urug")),
    priced(12, "3", "Pemadatan", "5000"),
    row(13, text("B13", "TOTAL"), number("H13", "15000")),
)
LONG_LINES = {
    4: "4 G0",
    5: "5 I1",
    6: "6 D2",
    7: "7 I1",
    8: "8 G0",
    9: "9 I1",
    10: "10 I1",
    11: "11 D2",
    12: "12 I1",
    13: "13 T0",
}


def perfect(whole: dict):
    """A perfect AI for the answer `whole` gives in one request: each request
    gets the lines of the rows it shows, the first with the structure."""
    lines = {
        table["sheet"]: {
            int(line.split()[0]): line for line in table["rows"].split("\n")
        }
        for table in whole["tables"]
    }

    def answer(request):
        sent = json.loads(request.content)
        if "part" in sent:
            mine = lines[sent["part"]["sheet"]]
            asked = [line["row"] for line in sent["part"]["rows"]]
            return {"rows": "\n".join(mine[r] for r in asked if r in mine)}
        shown = {s["name"]: [line["row"] for line in s["rows"]] for s in sent["sheets"]}
        tables = [
            table
            | {
                "rows": "\n".join(
                    lines[table["sheet"]][r]
                    for r in shown[table["sheet"]]
                    if r in lines[table["sheet"]]
                )
            }
            for table in whole["tables"]
        ]
        return whole | {"tables": tables}

    return answer


def by_rows(lines: dict[int, str]):
    """A perfect AI for ANSWER's one table with these lines."""
    table = ANSWER["tables"][0] | {"rows": "\n".join(lines.values())}
    return perfect(ANSWER | {"tables": [table]})


def parts_of(ai) -> list[dict]:
    return [
        sent["part"]
        for request in ai.requests
        if "part" in (sent := json.loads(request.content))
    ]


def test_a_long_sheet_is_read_in_parts_sent_together_and_joined_into_one_tree(
    start, caplog
):
    answer = by_rows(LONG_LINES)
    arrived = []

    async def together(request):
        # Each part waits until the other has arrived: parts sent one after
        # the other would never both arrive.
        if "part" in json.loads(request.content):
            arrived.append(request)
            async with asyncio.timeout(2):
                while len(arrived) < 2:
                    await asyncio.sleep(0.01)
        return answer(request)

    client, ai = start(together, spreadsheet_part_rows=4)

    with caplog.at_level("INFO", logger="app.extraction"):
        response = read(client, workbook(LONG))

    rows = rows_of(response)
    first = json.loads(ai.requests[0].content)["sheets"][0]
    assert [line["row"] for line in first["rows"]] == [1, 3, 4, 5]
    assert first["more_rows"] == 8
    header, group, item = (
        first["rows"][1],
        first["rows"][2],
        first["rows"][3],
    )
    one, two = parts_of(ai)
    assert one == {
        "sheet": "RAB",
        "columns": COLUMNS,
        "headings": [header],
        # The first answer's rows, one of each kind and level, as examples.
        "examples": [{"line": "4 G0", **group}, {"line": "5 I1", **item}],
        "above": [],
        "rows": [
            {"row": 6, "cells": {"A6": "-", "B6": "Termasuk demobilisasi"}},
            {"row": 7, "cells": priced_cells(7, "2", "Direksi keet", "2000")},
            {"row": 8, "cells": {"A8": "II", "B8": "TANAH"}},
            {"row": 9, "cells": priced_cells(9, "1", "Galian", "3000")},
        ],
    }
    assert [line["row"] for line in two["above"]] == [6, 7, 8, 9]
    assert [line["row"] for line in two["rows"]] == [10, 11, 12, 13]
    assert (two["columns"], two["headings"]) == (COLUMNS, [header])
    # Every row once, each under its parent, wherever the parent was read.
    tree = {n: (line.get("parentId"), line["level"]) for n, line in rows.items()}
    assert tree == {
        4: (None, 0),
        5: ("RAB:r4", 1),
        6: ("RAB:r5", 2),
        7: ("RAB:r4", 1),
        8: (None, 0),
        9: ("RAB:r8", 1),
        10: ("RAB:r8", 1),
        11: ("RAB:r10", 2),
        12: ("RAB:r8", 1),
        13: (None, 0),
    }
    assert rows[9]["services"] == value("3000", "H9")
    assert rows[10]["services"] == value("4000", "H10")
    # The joined table is checked as one: its TOTAL is the sum of every part.
    assert response.json()["sheets"][0]["warnings"] == []
    (line,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("SPREADSHEET")
    ]
    assert "input_tokens=3600 output_tokens=1020 thinking_tokens=168" in line


def test_a_workbook_of_many_sheets_is_cut_too(start):
    # Three tables of four rows each: twelve rows together, more than one
    # request takes in parts of four (eight, twice the parts).
    names = ("SIPIL", "MEKANIKAL", "ELEKTRIKAL")
    tables = [
        sheet(
            name,
            HEADER,
            row(4, text("A4", "I"), text("B4", name)),
            priced(5, "1", "Pekerjaan satu", "1000"),
            priced(6, "2", "Pekerjaan dua", "2000"),
        )
        for name in names
    ]
    whole = ANSWER | {
        "tables": [
            ANSWER["tables"][0] | {"sheet": name, "rows": "4 G0\n5 I1\n6 I1"}
            for name in names
        ]
    }
    client, ai = start(perfect(whole), spreadsheet_part_rows=4)

    response = read(client, workbook(*tables))

    assert response.status_code == 200, response.text
    first = json.loads(ai.requests[0].content)["sheets"]
    assert [[line["row"] for line in s["rows"]] for s in first] == [[3, 4]] * 3
    assert [s["more_rows"] for s in first] == [2, 2, 2]
    parts = parts_of(ai)
    assert sorted(p["sheet"] for p in parts) == sorted(names)
    assert [[line["row"] for line in p["rows"]] for p in parts] == [[5, 6]] * 3
    for table in response.json()["sheets"]:
        name = table["id"]
        assert [(r["id"], r.get("parentId")) for r in table["rows"]] == [
            (f"{name}:r4", None),
            (f"{name}:r5", f"{name}:r4"),
            (f"{name}:r6", f"{name}:r4"),
        ]


def test_a_line_about_a_row_another_request_shows_is_left_to_that_request(start):
    answer = by_rows(LONG_LINES)

    def eager(request):
        # Each request also answers the rows around it, and answers them wrong.
        data = answer(request)
        sent = json.loads(request.content)
        if "part" in sent:
            other = "10 G0" if sent["part"]["rows"][0]["row"] == 6 else "9 G0"
            data["rows"] = f"5 G0\n{data['rows']}\n{other}"
        else:
            data["tables"][0]["rows"] += "\n6 I1\n9 G0"
        return data

    client, _ = start(eager, spreadsheet_part_rows=4)

    rows = rows_of(read(client, workbook(LONG)))

    assert list(rows) == [4, 5, 6, 7, 8, 9, 10, 11, 12, 13]
    shown = {n: (line["kind"], line["level"]) for n, line in rows.items()}
    assert shown[5] == ("ITEM", 1) and shown[6] == ("NOTE", 2)
    assert shown[9] == ("ITEM", 1) and shown[10] == ("ITEM", 1)


def test_a_long_workbook_that_is_no_input_asks_for_no_part(start):
    # Whatever its tables say: a workbook that is no OE or Rincian Penawaran
    # has none to read on.
    nothing = ANSWER | {"document_kind": "NOT_INPUT", "tables": [{"sheet": "RAB"}]}
    client, ai = start(nothing, spreadsheet_part_rows=4)

    response = read(client, workbook(LONG))

    assert response.status_code == 200, response.text
    assert response.json() == {
        "document_kind": "NOT_INPUT",
        "sheet_id": None,
        "sheets": [],
    }
    assert len(ai.requests) == 1 and parts_of(ai) == []


def failing_once(answer, failed: list, failure=None):
    """`answer`, except that the first part (6–9) fails its first time."""

    def once(request):
        sent = json.loads(request.content)
        if "part" in sent and sent["part"]["rows"][0]["row"] == 6 and not failed:
            failed.append(request)
            if failure is not None:
                raise failure
            return {"rows": "6 D2\n7 Item"}
        return answer(request)

    return once


@pytest.mark.parametrize(
    "failure",
    [
        None,
        ExtractionFailed("INVALID_EXTRACTION", Usage("fake-structure-1", 500, 90, 0)),
    ],
    ids=["an answer that cannot be used", "a reply that is not an answer"],
)
def test_a_part_that_fails_is_sent_once_more(start, failure, caplog):
    failed = []
    client, ai = start(
        failing_once(by_rows(LONG_LINES), failed, failure), spreadsheet_part_rows=4
    )

    with caplog.at_level("INFO", logger="app.extraction"):
        rows = rows_of(read(client, workbook(LONG)))

    assert list(rows) == [4, 5, 6, 7, 8, 9, 10, 11, 12, 13]
    assert len(failed) == 1 and len(parts_of(ai)) == 3
    (line,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("SPREADSHEET")
    ]
    # Every request counts, the one that failed too.
    if failure is None:
        assert "input_tokens=4800 output_tokens=1360 thinking_tokens=224" in line
    else:
        assert "input_tokens=4100 output_tokens=1110 thinking_tokens=168" in line


@pytest.mark.parametrize(
    "broken_request,reason,tries",
    [
        ("part", "INVALID_ANSWER reason=LINE", 2),
        ("first", "INVALID_ANSWER reason=ROW_KIND", 2),
        ("refused", "PROVIDER_REJECTED", 1),
        # Not a failure of the AI: sending again would not help.
        ("error", "PROVIDER_ERROR type=RuntimeError", 1),
    ],
)
def test_a_part_that_fails_twice_leaves_the_file_unread(
    start, broken_request, reason, tries, caplog
):
    answer = by_rows(LONG_LINES)
    asked = []

    def broken(request):
        sent = json.loads(request.content)
        is_part = "part" in sent
        if broken_request == "part" and is_part and sent["part"]["rows"][0]["row"] == 6:
            asked.append(request)
            return {"rows": "6 D2\n7 Item"}
        if broken_request == "first" and not is_part:
            asked.append(request)
            return ANSWER | {"tables": [ANSWER["tables"][0] | {"rows": "4 X0"}]}
        if broken_request == "refused" and not is_part:
            asked.append(request)
            raise ExtractionFailed("PROVIDER_REJECTED")
        if (
            broken_request == "error"
            and is_part
            and sent["part"]["rows"][0]["row"] == 6
        ):
            asked.append(request)
            raise RuntimeError("Mobilisasi 1000")
        return answer(request)

    client, ai = start(broken, spreadsheet_part_rows=4)

    with caplog.at_level("INFO", logger="app.extraction"):
        response = read(client, workbook(LONG))

    assert (response.status_code, code(response)) == (503, "SPREADSHEET_NOT_READ")
    (line,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("SPREADSHEET")
    ]
    assert line.startswith("SPREADSHEET_READ_FAILED")
    assert line.endswith(f" code={reason}")
    if broken_request in ("part", "error"):
        assert len(asked) == tries
    else:
        # No part is asked for without a first answer to go on.
        assert len(asked) == tries and parts_of(ai) == []


def test_a_first_answer_broken_twice_logs_both_reasons_and_the_role(start, caplog):
    answers = iter(
        [
            ANSWER | {"tables": [ANSWER["tables"][0] | {"header_rows": [2]}]},
            ANSWER
            | {"tables": [ANSWER["tables"][0] | {"rows": "4 G0\n5 I1 TOTAL=H5"}]},
        ]
    )
    client, _ = start(lambda request: next(answers), spreadsheet_part_rows=4)

    with caplog.at_level("INFO", logger="app.extraction"):
        response = read(client, workbook(LONG))

    assert (response.status_code, code(response)) == (503, "SPREADSHEET_NOT_READ")
    (line,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("SPREADSHEET")
    ]
    assert line.endswith(
        " earlier=INVALID_ANSWER:HEADER_ROW code=INVALID_ANSWER reason=CELL_ROLE"
        " role=TOTAL"
    )


def test_a_reading_names_what_of_the_answer_it_left_out(start, caplog):
    rows = "4 G0\n5 I1 NUMBER=A5 UNIT=D5\n6 T0 AMOUNT_COMBINED=H6 NUMBER=A6"
    client, _ = start(
        broken(lambda a, t: (_set(t, "header_rows", [2, 3]), _set(t, "rows", rows)))
    )

    with caplog.at_level("INFO", logger="app.extraction"):
        rows_of(read(client, workbook(RAB)))

    (line,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("SPREADSHEET")
    ]
    assert line.startswith("SPREADSHEET_READ ")
    assert " left_out=HEADER_ROW:1,NUMBER:2,UNIT:1" in line


def test_the_other_parts_are_answered_when_one_fails(start):
    answer = by_rows(LONG_LINES)
    answered = []

    async def one_broken(request):
        sent = json.loads(request.content)
        if "part" in sent and sent["part"]["rows"][0]["row"] == 6:
            return {"rows": "6 Item"}
        if "part" in sent:
            # Still on its way when the other part has failed twice.
            await asyncio.sleep(0.2)
            answered.append(request)
        return answer(request)

    client, _ = start(one_broken, spreadsheet_part_rows=4)

    response = read(client, workbook(LONG))

    assert response.status_code == 503
    # Paid for all the same: its answer is not thrown away on the way.
    assert len(answered) == 1


def test_a_reading_that_outlasts_its_deadline_leaves_the_file_unread(start, caplog):
    async def slow(request):
        await asyncio.sleep(5)

    client, _ = start(slow, spreadsheet_deadline_seconds=0.2)

    with caplog.at_level("INFO", logger="app.extraction"):
        response = read(client, workbook(RAB))

    assert (response.status_code, code(response)) == (503, "SPREADSHEET_NOT_READ")
    (line,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("SPREADSHEET")
    ]
    assert line.startswith("SPREADSHEET_READ_FAILED")
    assert line.endswith(" code=DEADLINE")


# --- the endpoint -------------------------------------------------------------


def test_without_permission_for_external_ai_nothing_is_opened_or_sent(start):
    client, ai = start(ANSWER, allowed=False)

    response = read(client, workbook(RAB))

    assert response.status_code == 503
    assert code(response) == "SPREADSHEET_READING_DISABLED"
    assert ai.requests == []


@pytest.mark.parametrize(
    "content,filename,status,error",
    [
        (b"PK\x03\x04 not a workbook", "OE.xlsx", 422, "DOCUMENT_UNREADABLE"),
        (b"%PDF-1.7", "OE.xlsx", 415, "DOCUMENT_TYPE_MISMATCH"),
        (workbook(RAB), "OE.pdf", 415, "UNSUPPORTED_DOCUMENT"),
        (workbook(RAB), "../OE.xlsx", 422, "INVALID_DOCUMENT_FILENAME"),
    ],
)
def test_a_file_that_cannot_be_opened_never_reaches_the_ai(
    start, content, filename, status, error
):
    client, ai = start(ANSWER)

    response = read(client, content, filename=filename)

    assert (response.status_code, code(response)) == (status, error)
    assert ai.requests == []


# --- formats: .xlsm and .xls, and what no longer refuses a file -----------------


def test_a_macro_workbook_is_read_without_its_macros(start):
    client, ai = start(ANSWER)
    content = workbook(RAB, macro_sheet("Makro1"), macros=True)

    response = read(client, content, filename="OE Fiktif.xlsm")

    assert response.status_code == 200, response.text
    assert response.json()["sheets"][0]["rows"][1]["material"] == value(
        "3000000", "G5", formula="C5*E5"
    )
    # Only worksheets go out: the macro sheet and the VBA project never do.
    assert [s["name"] for s in sent(ai)["sheets"]] == ["RAB"]
    assert "Makro" not in ai.requests[0].content
    assert "Auto_Open" not in ai.requests[0].content


def test_formatted_empty_rows_to_the_last_row_and_a_chart_sheet_are_no_refusal(
    start,
):
    # Thousands of formatted empty rows, the last one Excel's last, each
    # formatted across to Excel's last column.
    tail = [
        row(r, f'<c r="A{r}" s="1"/>', f'<c r="XFD{r}" s="1"/>', style=1)
        for r in (*range(7, 6007), 1_048_576)
    ]
    long_rab = RAB | {
        "body": RAB["body"].replace("</sheetData>", "".join(tail) + "</sheetData>")
    }
    client, ai = start(ANSWER)
    content = workbook(
        chart_sheet("Grafik"),
        long_rab,
        chart_sheet("Grafik Biaya"),
        dimension="A1:XFD1048576",
        styles=STYLES,
    )

    response = read(client, content)

    assert response.status_code == 200, response.text
    assert [r["sourceRow"] for r in response.json()["sheets"][0]["rows"]] == [4, 5, 6]
    (out,) = sent(ai)["sheets"]
    assert out["name"] == "RAB"
    assert [r["row"] for r in out["rows"]] == [1, 3, 4, 5, 6]


# RAB as Excel 97-2003 writes it: a formula keeps its result, not its text.
RAB_XLS = XlsSheet(
    "RAB",
    cells={
        (0, 0): "OWNER ESTIMATE PEKERJAAN FIKTIF",
        **{
            (2, c): label
            for c, label in enumerate(
                (
                    "No",
                    "Uraian",
                    "Vol",
                    "Sat",
                    "Harga Satuan Material",
                    "Harga Satuan Jasa",
                    "Jumlah Material",
                    "Jumlah Jasa",
                )
            )
        },
        (3, 0): "I",
        (3, 1): "PEKERJAAN PERSIAPAN",
        (4, 0): "1",
        (4, 1): "Mobilisasi alat",
        (4, 2): 2.0,
        (4, 3): "ls",
        (4, 4): 1500000.0,
        (4, 5): 250000.5,
        (4, 6): ("formula", 3000000.0),
        (4, 7): ("formula", 500001.0),
        (5, 1): "TOTAL",
        (5, 7): ("formula", 3500001.0),
    },
    formats={(4, 4): '"Rp"\\ #,##0.00', (4, 5): "0.00%"},
    merged=((0, 0, 0, 7),),
    hidden_rows=(5,),
    hidden_columns=(3,),
)


def test_an_xls_is_read_by_the_same_reader(start):
    client, ai = start(ANSWER)
    content = make_xls(
        RAB_XLS,
        XlsSheet("Grafik", kind=2),
        XlsSheet("Makro1", kind=1, cells={(0, 0): "Makro rahasia"}),
        XlsSheet("Catatan", cells={(0, 0): "Lampiran"}, visibility=1),
        vba_project=True,
    )

    response = read(client, content, filename="OE Fiktif.xls")

    assert response.status_code == 200, response.text
    rows = response.json()["sheets"][0]["rows"]
    assert [r["sourceRow"] for r in rows] == [4, 5, 6]
    assert rows[1]["material"] == value("3000000", "G5")
    assert rows[1]["unitPrice"] == {
        "material": value("1500000", "E5"),
        "services": value("250000.5", "F5"),
    }
    assert rows[2]["combined"] == value("3500001", "H6")
    out = sent(ai)
    assert [s["name"] for s in out["sheets"]] == ["RAB", "Catatan"]
    rab = out["sheets"][0]
    assert rab["merged"] == ["A1:H1"]
    assert rab["hidden_columns"] == ["D"]
    assert rab["rows"][3] == {
        "row": 5,
        "cells": {
            "A5": "1",
            "B5": "Mobilisasi alat",
            "C5": {"number": "2"},
            "D5": "ls",
            "E5": {"number": "1500000", "format": "currency"},
            "F5": {"number": "250000.5", "format": "percent"},
            "G5": {"number": "3000000"},
            "H5": {"number": "500001"},
        },
    }
    assert rab["rows"][4]["hidden"] is True
    assert out["sheets"][1]["hidden"] is True
    assert "Makro" not in ai.requests[0].content


@pytest.mark.parametrize(
    "content,error",
    [
        (make_xls(RAB_XLS, encrypted=True), "ENCRYPTED_DOCUMENT"),
        # An OLE file without a workbook, such as an encrypted XLSX.
        (
            make_xls(RAB_XLS).replace(
                "Workbook".encode("utf-16-le"), "Wordbook".encode("utf-16-le")
            ),
            "ENCRYPTED_OR_UNSUPPORTED_DOCUMENT",
        ),
        (make_xls(RAB_XLS)[:2000], "DOCUMENT_UNREADABLE"),
    ],
)
def test_an_xls_that_cannot_be_opened_never_reaches_the_ai(start, content, error):
    client, ai = start(ANSWER)

    response = read(client, content, filename="OE Fiktif.xls")

    assert (response.status_code, code(response)) == (422, error)
    assert ai.requests == []


def test_a_workbook_sent_as_content_is_not_read(start):
    client, ai = start(ANSWER)

    response = client.post(
        "/api/spreadsheet-readings",
        json={"filename": "OE.xlsx", "content": "UEsDBA==", "role": "OE"},
    )

    assert (response.status_code, code(response)) == (422, "STORED_FILE_REQUIRED")
    assert ai.requests == []


FIFTY_MIB = 50 * 1024 * 1024
# One workbook under the link caches, so they are written once.
RAB_BOOK = workbook(RAB)


def test_a_50_mib_workbook_large_for_its_link_caches_is_read(start):
    client, ai = start(ANSWER)

    response = read(client, linked_workbook(RAB_BOOK, FIFTY_MIB))

    assert response.status_code == 200, response.text
    assert response.json()["sheet_id"] == "RAB"
    # Only the worksheet goes to the AI, never a link cache.
    assert [sheet["name"] for sheet in sent(ai)["sheets"]] == ["RAB"]


def test_a_file_over_50_mib_is_refused_before_the_ai(start):
    client, ai = start(ANSWER)

    response = read(client, linked_workbook(RAB_BOOK, FIFTY_MIB + 1))

    assert (response.status_code, code(response)) == (413, "DOCUMENT_TOO_LARGE")
    assert ai.requests == []


def test_the_spreadsheet_limit_is_its_own_setting(start):
    client, ai = start(ANSWER, max_spreadsheet_bytes=len(workbook(RAB)) - 1)

    response = read(client, workbook(RAB))

    assert (response.status_code, code(response)) == (413, "DOCUMENT_TOO_LARGE")
    assert ai.requests == []


def test_only_an_akun_that_is_signed_in_can_read(start):
    client, ai = start(ANSWER, signed_in=False)

    response = read(client, workbook(RAB))

    assert (response.status_code, response.json()) == (
        401,
        {"error_code": "SESSION_EXPIRED"},
    )
    assert ai.requests == []


def test_a_reading_keeps_no_file_and_logs_its_tokens_without_content(
    start, tmp_path, caplog
):
    client, _ = start(ANSWER)
    runtime = tmp_path / "runtime"
    stored = stored_file(client, workbook(RAB), filename="OE Rahasia.xlsx")
    # The stored upload is the browser's; the reading adds no file of its own.
    before = sorted(runtime.rglob("*"))

    with caplog.at_level("INFO", logger="app.extraction"):
        response = client.post(
            "/api/spreadsheet-readings",
            json={"filename": "OE Rahasia.xlsx", "stored_file": stored, "role": "OE"},
        )

    assert response.status_code == 200
    assert sorted(runtime.rglob("*")) == before
    (line,) = [
        m for r in caplog.records if (m := r.getMessage()).startswith("SPREADSHEET")
    ]
    assert line.startswith(
        "SPREADSHEET_READ provider=fake model=fake-structure-1 "
        "input_tokens=1200 output_tokens=340 thinking_tokens=56 seconds="
    )
    for content in ("Rahasia", "Mobilisasi", "1500000", "RAB"):
        assert content not in caplog.text


def test_a_workbook_that_links_another_workbook_is_read_without_a_warning(start):
    # Its figures are the results Excel stored, read like any other.
    linked = RAB | {"body": RAB["body"].replace("<f>C5*E5</f>", "<f>[1]Harga!E5</f>")}
    client, _ = start(ANSWER)

    response = read(client, workbook(linked))

    assert response.status_code == 200, response.text
    (table,) = response.json()["sheets"]
    assert table["warnings"] == []
    assert table["rows"][1]["material"] == value("3000000", "G5", formula="[1]Harga!E5")


# --- the Gemini adapter, with a fake HTTP transport ---------------------------------


def gemini_answer(body, *, finish="STOP", usage=None):
    return httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "finishReason": finish,
                    "content": {
                        "parts": [
                            {"text": "thinking", "thought": True},
                            {
                                "text": body
                                if isinstance(body, str)
                                else json.dumps(body)
                            },
                        ]
                    },
                }
            ],
            "usageMetadata": usage
            or {
                "promptTokenCount": 2100,
                "candidatesTokenCount": 410,
                "thoughtsTokenCount": 95,
                "totalTokenCount": 2605,
            },
        },
    )


def settings(**values) -> Settings:
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


def test_spreadsheets_have_their_own_model_setting(monkeypatch):
    default = select_spreadsheet_client(settings(gemini_model="gemini-other"))
    assert (default.model, default.thinking_level) == ("gemini-3.8-flash", "low")
    assert settings(spreadsheet_model=" ").spreadsheet_model == "gemini-3.8-flash"
    monkeypatch.setenv("PRISM_SPREADSHEET_MODEL", "gemini-3.8-pro")
    monkeypatch.setenv("PRISM_SPREADSHEET_THINKING_LEVEL", "medium")
    monkeypatch.setenv("PRISM_SPREADSHEET_ATTEMPT_SECONDS", "45")
    monkeypatch.setenv("PRISM_SPREADSHEET_REQUEST_SECONDS", "75")
    chosen = select_spreadsheet_client(settings(gemini_max_attempts=2))
    assert (chosen.model, chosen.thinking_level, chosen.max_attempts) == (
        "gemini-3.8-pro",
        "medium",
        2,
    )
    # One request, its retries included; the whole reading has its own limit.
    assert (chosen.attempt_seconds, chosen.deadline_seconds) == (45, 75)


def test_gemini_is_asked_for_structured_output_with_the_fixed_schema(
    database, session_for, tmp_path
):
    script = Script(gemini_answer(ANSWER))
    gemini = GeminiProvider(
        KEY,
        "gemini-3.8-flash",
        thinking_level="low",
        transport=httpx.MockTransport(script),
        sleep=Sleeps(),
    )
    application = create_app(
        settings(upload_root=tmp_path / "runtime", extraction_external_allowed=True),
        database=database,
        spreadsheet_client=gemini,
    )
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client)
        response = read(client, workbook(RAB))

    assert response.status_code == 200, response.text
    assert response.json()["sheets"][0]["rows"][1]["material"] == value(
        "3000000", "G5", formula="C5*E5"
    )
    (request,) = script.requests
    assert request.url.path == "/v1beta/models/gemini-3.8-flash:generateContent"
    assert request.headers["x-goog-api-key"] == KEY
    body = json.loads(request.content)
    assert body["systemInstruction"] == {"parts": [{"text": INSTRUCTIONS}]}
    assert body["generationConfig"] == {
        "responseMimeType": "application/json",
        "responseJsonSchema": ANSWER_SCHEMA,
        "maxOutputTokens": 65536,
        "thinkingConfig": {"thinkingLevel": "low"},
    }
    (part,) = body["contents"][0]["parts"]
    assert json.loads(part["text"])["sheets"][0]["name"] == "RAB"


def test_gemini_tokens_are_read_from_its_reply_and_temporary_failures_retried():
    sleeps = Sleeps()
    script = Script(httpx.Response(503), gemini_answer({"document_kind": "OE"}))
    gemini = GeminiProvider(
        KEY, "gemini-3.8-flash", transport=httpx.MockTransport(script), sleep=sleeps
    )

    reply = asyncio.run(gemini.generate(REQUEST))

    assert reply.data == {"document_kind": "OE"}
    assert reply.usage == Usage("gemini-3.8-flash", 2100, 410, 95)
    assert len(script.requests) == 2 and len(sleeps.delays) == 1


@pytest.mark.parametrize(
    "response",
    [
        gemini_answer("{not json"),
        gemini_answer(ANSWER, finish="MAX_TOKENS"),
    ],
    ids=["not JSON", "cut off"],
)
def test_a_gemini_reply_that_is_not_an_answer_fails_with_its_tokens(response):
    script = Script(response)
    gemini = GeminiProvider(
        KEY, "gemini-3.8-flash", transport=httpx.MockTransport(script), sleep=Sleeps()
    )

    with pytest.raises(ExtractionFailed) as failure:
        asyncio.run(gemini.generate(REQUEST))

    assert failure.value.code == "INVALID_EXTRACTION"
    assert failure.value.usage == Usage("gemini-3.8-flash", 2100, 410, 95)
    assert len(script.requests) == 1
