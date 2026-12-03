"""Independently constructed OOXML exercises source and resource boundaries."""

from dataclasses import FrozenInstanceError, replace
from decimal import Decimal
from xml.sax.saxutils import escape

import pytest
from test_document_validation import make_xlsx, workbook_parts

from app.modules.price_deviation.contracts import ValueStatus, WorkbookParseError
from app.modules.price_deviation.infrastructure.parser_limits import ParserLimits
from app.modules.price_deviation.infrastructure.xlsx_parser import (
    DeterministicWorkbookParser,
    column_name,
)


def cell(ref, text=None, *, raw=None, kind=None, formula=None, cache=True):
    attr = f' t="{kind}"' if kind else (' t="inlineStr"' if text is not None else "")
    body = f"<is><t>{escape(text)}</t></is>" if text is not None else ""
    if formula is not None:
        body += f"<f>{escape(formula)}</f>"
    if cache and text is None and (raw is not None or formula is not None):
        body += f"<v>{escape(raw or '')}</v>"
    return f'<c r="{ref}"{attr}>{body}</c>'


def row(number, *cells):
    return f'<row r="{number}">{"".join(cells)}</row>'


def fixture(
    *body_rows, groups=1, header_row=1, shared=None, merges=None, external=False
):
    h = header_row
    headers = [
        cell(f"A{h}", "Code"),
        cell(f"B{h}", "Description"),
        cell(f"D{h}", "Quantity"),
        cell(f"E{h}", "Unit"),
    ]
    second, third, merge_refs = [], [], []
    for index in range(groups):
        cols = [column_name(6 + index * 4 + offset) for offset in range(4)]
        headers.append(cell(f"{cols[0]}{h}", f"Price Set {index + 1}"))
        second.extend(
            [
                cell(f"{cols[0]}{h + 1}", "Unit Price"),
                cell(f"{cols[2]}{h + 1}", "Amount"),
            ]
        )
        third.extend(
            cell(f"{col}{h + 2}", category)
            for col, category in zip(
                cols, ("Material", "Service", "Material", "Service"), strict=True
            )
        )
        merge_refs.extend(
            [
                f"{cols[0]}{h}:{cols[3]}{h}",
                f"{cols[0]}{h + 1}:{cols[1]}{h + 1}",
                f"{cols[2]}{h + 1}:{cols[3]}{h + 1}",
            ]
        )
    merge_refs.append(f"B{h}:C{h + 2}")
    merge_refs.extend(merges or [])
    body = (
        "<sheetData>"
        + row(h, *headers)
        + row(h + 1, *second)
        + row(h + 2, *third)
        + "".join(body_rows)
        + "</sheetData>"
    )
    body += (
        "<mergeCells>"
        + "".join(f'<mergeCell ref="{ref}"/>' for ref in merge_refs)
        + "</mergeCells>"
    )
    parts = workbook_parts(sheet_body=body, external=external)
    if shared is not None:
        from app.modules.documents.infrastructure.validation import SHEET_NS

        parts["xl/sharedStrings.xml"] = (
            f'<sst xmlns="{SHEET_NS}">'
            + "".join(f"<si><t>{escape(s)}</t></si>" for s in shared)
            + "</sst>"
        )
    return make_xlsx(parts)


def item(
    number=5,
    *,
    description="Independent pump",
    code="A1",
    quantity="2",
    unit="ea",
    price="64.080000000000013",
    price_xml=None,
):
    return row(
        number,
        cell(f"A{number}", code),
        cell(f"B{number}", description),
        cell(f"D{number}", raw=quantity),
        cell(f"E{number}", unit),
        price_xml or cell(f"F{number}", raw=price),
    )


def parse(content, limits=None, document_id="doc"):
    return DeterministicWorkbookParser(limits).parse(document_id, content)


def test_exact_lexemes_groups_evidence_and_missing_service():
    result = parse(fixture(item(), groups=3, external=True))
    assert len(result.groups) == 3
    assert len(result.components) == 6
    assert [g.label for g in result.groups] == [
        "Price Set 1",
        "Price Set 2",
        "Price Set 3",
    ]
    first = result.components[0]
    assert first.unit_price.numeric_value == Decimal("64.080000000000013")
    assert first.unit_price.raw_lexeme == "64.080000000000013"
    assert (
        first.unit_price.coordinate,
        first.unit_price.document_id,
        first.unit_price.sheet_name,
        first.unit_price.sheet_id,
    ) == ("F5", "doc", "Fictional", "1")
    assert first.quantity.numeric_value == Decimal("2")
    assert result.components[1].unit_price.status == ValueStatus.MISSING
    assert all(c.review_status == "UNCONFIRMED" for c in result.components)
    assert len({c.candidate_id for c in result.components}) == 6
    with pytest.raises(FrozenInstanceError):
        first.row = 99
    assert (
        parse(fixture(item()), document_id="another").components[0].candidate_id
        != first.candidate_id
    )


@pytest.mark.parametrize(
    "kind,raw,cache,status,numeric",
    [
        (None, "0", True, ValueStatus.NUMERIC, Decimal("0")),
        (
            None,
            "64.080000000000013",
            True,
            ValueStatus.NUMERIC,
            Decimal("64.080000000000013"),
        ),
        (None, None, False, ValueStatus.MISSING_CACHE, None),
        (None, "", True, ValueStatus.EMPTY_CACHE, None),
        ("str", "100", True, ValueStatus.TEXT_CACHE, None),
        ("e", "#VALUE!", True, ValueStatus.ERROR, None),
        ("b", "1", True, ValueStatus.BOOLEAN, None),
        (None, "NaN", True, ValueStatus.NONFINITE, None),
        (None, "Infinity", True, ValueStatus.NONFINITE, None),
        (None, "bad", True, ValueStatus.INVALID, None),
    ],
)
def test_formulas_never_execute_or_assume_cache_fresh(
    kind, raw, cache, status, numeric
):
    value = (
        parse(
            fixture(
                item(
                    price_xml=cell(
                        "F5",
                        raw=raw,
                        kind=kind,
                        formula='WEBSERVICE("https://example.invalid")',
                        cache=cache,
                    )
                )
            )
        )
        .components[0]
        .unit_price
    )
    assert (value.status, value.numeric_value, value.cache_freshness) == (
        status,
        numeric,
        "UNVERIFIED",
    )
    assert value.formula.startswith("WEBSERVICE")


@pytest.mark.parametrize(
    "text,status,numeric",
    [
        ("Rp 1.234,50", ValueStatus.NUMERIC, Decimal("1234.50")),
        ("1,234", ValueStatus.AMBIGUOUS, None),
        ("1.234", ValueStatus.AMBIGUOUS, None),
        ("0", ValueStatus.NUMERIC, Decimal("0")),
        ("", ValueStatus.MISSING, None),
    ],
)
def test_conservative_text_prices(text, status, numeric):
    value = parse(fixture(item(price_xml=cell("F5", text)))).components[0].unit_price
    assert (value.status, value.numeric_value, value.text) == (status, numeric, text)


def test_nested_repeated_codes_titles_subtotals_support_and_body_merges():
    result = parse(
        fixture(
            row(4, cell("A4", "I"), cell("B4", "North section")),
            item(5, code="1.1"),
            row(
                6,
                cell("B6", "1.1"),
                cell("C6", "Nested valve"),
                cell("D6", raw="4"),
                cell("E6", "ea"),
            ),
            row(7, cell("A7", "II"), cell("B7", "South section")),
            item(8, code="1.1"),
            row(9, cell("B9", "Subtotal"), cell("F9", raw="1000")),
            row(10, cell("B10", "-"), cell("C10", "Supporting explanation")),
            row(11, cell("B11", "Unclear label")),
            row(12, cell("A12", "3"), cell("D12", raw="4"), cell("E12", "ea")),
            merges=["B11:C12"],
        )
    )
    assert len(result.components) == 6
    assert result.components[2].description.coordinate == "C6"
    assert result.components[2].code.coordinate == "B6"
    assert result.components[0].section_context[0].text == "North section"
    assert result.components[4].section_context[0].text == "South section"
    assert {n.role for n in result.notices} >= {
        "SECTION",
        "SUBTOTAL",
        "SUPPORT",
        "UNCLEAR",
    }
    assert all(c.row != 12 for c in result.components)


def test_reordered_columns_derive_from_headers_not_letters():
    import io
    import re
    import zipfile

    with zipfile.ZipFile(io.BytesIO(fixture(item()))) as archive:
        parts = {n: archive.read(n).decode() for n in archive.namelist()}

    def shift(match):
        number = 0
        for ch in match[1]:
            number = number * 26 + ord(ch) - 64
        return column_name(number + 2) + match[2]

    parts["xl/worksheets/sheet1.xml"] = re.sub(
        r"([A-Z]+)([0-9]+)", shift, parts["xl/worksheets/sheet1.xml"]
    )
    result = parse(make_xlsx(parts))
    assert result.components[0].unit_price.coordinate == "H5"
    assert result.components[0].description.coordinate == "D5"


def test_formula_text_description_and_unit_retained_as_unverified_evidence():
    result = parse(
        fixture(
            row(
                5,
                cell("A5", "A1"),
                cell("B5", raw="Independent pump", kind="str", formula="B4"),
                cell("D5", raw="2"),
                cell("E5", raw="ea", kind="str", formula="E4"),
                cell("F5", raw="3"),
            )
        )
    )
    assert len(result.components) == 2
    assert result.components[0].description.status == ValueStatus.TEXT_CACHE
    assert result.components[0].unit.status == ValueStatus.TEXT_CACHE


def test_unknown_layout_and_headers_outside_search_capacity():
    assert parse(make_xlsx()).sheets[0].layout_status == "UNSUPPORTED_LAYOUT"
    assert (
        parse(fixture(item(70), header_row=65)).sheets[0].layout_status
        == "UNSUPPORTED_LAYOUT"
    )
    assert (
        parse(fixture(item()), replace(ParserLimits(), header_depth=1))
        .sheets[0]
        .layout_status
        == "UNSUPPORTED_LAYOUT"
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("text_bytes", 10),
        ("text_value_bytes", 4),
        ("shared_strings", 1),
        ("shared_text_bytes", 4),
        ("merged_ranges", 1),
        ("groups", 1),
        ("components", 1),
        ("evidence_bytes", 150),
        ("header_comparisons", 1),
    ],
)
def test_additional_caps_raise_without_partial_return(field, value):
    with pytest.raises(WorkbookParseError, match="TECHNICAL_CAPACITY_EXCEEDED"):
        parse(
            fixture(item(), groups=2, shared=["independent", "second"]),
            replace(ParserLimits(), **{field: value}),
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("zip_entries", 4),
        ("expanded_bytes", 500),
        ("entry_bytes", 100),
        ("worksheets", 0),
        ("rows", 4),
        ("columns", 5),
        ("cells", 2),
        ("xml_depth", 2),
        ("xml_nodes", 3),
    ],
)
def test_structural_caps_reused_and_mapped(field, value):
    limits = ParserLimits()
    with pytest.raises(WorkbookParseError, match="TECHNICAL_CAPACITY_EXCEEDED"):
        parse(
            fixture(item()),
            replace(limits, structural=replace(limits.structural, **{field: value})),
        )


def test_large_merge_area_is_interval_not_expanded_and_endpoints_bounded():
    # To the edge of Excel's grid, and not one column past it.
    result = parse(fixture(item(), merges=["H4:XFD1048576"]))
    assert len(result.sheets[0].cells) < 30
    assert result.sheets[0].merged_ranges[-1] == "H4:XFD1048576"
    with pytest.raises(WorkbookParseError, match="TECHNICAL_CAPACITY_EXCEEDED"):
        parse(fixture(item(), merges=["H4:XFE1048576"]))


def test_shared_string_fanout_counted_in_materialized_evidence():
    content = fixture(
        *[item(n, price_xml=cell(f"F{n}", raw="0", kind="s")) for n in range(5, 25)],
        shared=["x" * 1000],
    )
    with pytest.raises(WorkbookParseError, match="TECHNICAL_CAPACITY_EXCEEDED"):
        parse(content, replace(ParserLimits(), evidence_bytes=20_000))


def test_missing_price_zero_and_blank_distinct_and_invalid_xml():
    result = parse(fixture(item(price="0")))
    assert result.components[0].unit_price.numeric_value == 0
    assert result.components[1].unit_price.numeric_value is None
    with pytest.raises(WorkbookParseError, match="DOCUMENT_UNREADABLE"):
        parse(b"not zip")
    with pytest.raises(WorkbookParseError, match="INVALID_DOCUMENT_ID"):
        parse(fixture(item()), document_id="")


def two_sheets(content):
    import io
    import zipfile

    from app.modules.documents.infrastructure.validation import (
        DOC_REL_NS,
        WORKSHEET_TYPE,
    )

    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        parts = {name: archive.read(name).decode() for name in archive.namelist()}
    parts["xl/worksheets/sheet2.xml"] = parts["xl/worksheets/sheet1.xml"]
    parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
        "</Types>",
        '<Override PartName="/xl/worksheets/sheet2.xml" '
        f'ContentType="{WORKSHEET_TYPE}"/></Types>',
    )
    parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(
        "</sheets>", '<sheet name="Second" sheetId="2" r:id="r2"/></sheets>'
    )
    parts["xl/_rels/workbook.xml.rels"] = parts["xl/_rels/workbook.xml.rels"].replace(
        "</Relationships>",
        f'<Relationship Id="r2" Type="{DOC_REL_NS}/worksheet" '
        'Target="worksheets/sheet2.xml"/></Relationships>',
    )
    return make_xlsx(parts)


def test_group_and_header_budgets_cumulative_across_sheets():
    content = two_sheets(fixture(item()))
    with pytest.raises(WorkbookParseError, match="TECHNICAL_CAPACITY_EXCEEDED"):
        parse(content, replace(ParserLimits(), groups=1))
    assert len(parse(content).groups) == 2
    # The same limit admits one layout but fails on accumulated interval work.
    single = fixture(item())
    for limit in range(1, 200):
        try:
            parse(single, replace(ParserLimits(), header_comparisons=limit))
            break
        except WorkbookParseError:
            pass
    else:
        pytest.fail("Unexpected header lookup cost")
    with pytest.raises(WorkbookParseError, match="TECHNICAL_CAPACITY_EXCEEDED"):
        parse(content, replace(ParserLimits(), header_comparisons=limit))


def test_nested_section_evidence_and_recap_distinct():
    result = parse(
        fixture(
            row(4, cell("A4", "I"), cell("B4", "Root")),
            row(5, cell("A5", "1.1"), cell("B5", "Subsection"), cell("D5")),
            item(6, code="1.1.1"),
        )
    )
    assert [e.text for e in result.components[0].section_context] == [
        "Root",
        "Subsection",
    ]
    recap = make_xlsx(
        workbook_parts(
            sheet_body="<sheetData>"
            + row(1, cell("B1", "Description"), cell("D1", "Amount"))
            + "</sheetData>"
        )
    )
    result = parse(recap)
    assert result.sheets[0].layout_status == "RECAP"
    assert result.notices[0].role == "RECAP"
    assert result.components == ()


@pytest.mark.parametrize(
    "kind,status",
    [
        ("b", ValueStatus.BOOLEAN),
        ("e", ValueStatus.ERROR),
        ("unknown", ValueStatus.INVALID),
    ],
)
def test_direct_non_numeric_xml_types_remain_invalid_candidates(kind, status):
    assert (
        parse(fixture(item(price_xml=cell("F5", raw="1", kind=kind))))
        .components[0]
        .unit_price.status
        == status
    )


def test_conflicting_merged_header_spans_are_structured_unsupported_layout():
    result = parse(fixture(item(), merges=["F1:H1"]))
    assert result.sheets[0].layout_status == "UNSUPPORTED_LAYOUT"
    assert not result.groups and not result.components
    assert result.notices[0].role == "UNSUPPORTED_LAYOUT"


def test_conflicting_description_headers_do_not_select_first():
    content = fixture(item())
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        parts = {name: archive.read(name).decode() for name in archive.namelist()}
    parts["xl/worksheets/sheet1.xml"] = parts["xl/worksheets/sheet1.xml"].replace(
        '<row r="2">', '<row r="2">' + cell("J2", "Description")
    )
    result = parse(make_xlsx(parts))
    assert result.sheets[0].layout_status == "UNSUPPORTED_LAYOUT"
    assert result.components == ()


def test_parser_version_for_source_run_provenance():
    from app.modules.price_deviation.infrastructure.xlsx_parser import PARSER_VERSION

    assert PARSER_VERSION == "pd-xlsx-xml-v1"
    assert DeterministicWorkbookParser().parser_version == PARSER_VERSION


@pytest.mark.parametrize("length", [100, 10000])
@pytest.mark.parametrize("formula", [None, "1E100"])
@pytest.mark.parametrize("trap", [True, False])
def test_platform_exponent_limit_is_invalid_candidate_with_caller_context_unchanged(
    length, formula, trap
):
    from decimal import InvalidOperation, localcontext

    lexeme = "1e" + "9" * length
    with localcontext() as context:
        context.prec = 2
        context.traps[InvalidOperation] = trap
        context.clear_flags()
        before = context.copy()
        result = parse(fixture(item(price_xml=cell("F5", raw=lexeme, formula=formula))))
        value = result.components[0].unit_price
        assert value.raw_lexeme == lexeme
        assert value.status == ValueStatus.INVALID
        assert value.numeric_value is None
        assert value.formula == formula
        assert value.cache_freshness == ("UNVERIFIED" if formula else None)
        assert context.prec == before.prec
        assert context.traps == before.traps
        assert context.flags == before.flags


def test_exact_xml_and_text_prices_do_not_round_under_small_decimal_context():
    from decimal import Inexact, Rounded, localcontext

    with localcontext() as context:
        context.prec = 2
        context.traps[Inexact] = True
        context.traps[Rounded] = True
        context.clear_flags()
        result = parse(fixture(item(5), item(6, price_xml=cell("F6", "Rp 1.234,50"))))
        assert result.components[0].unit_price.numeric_value == Decimal(
            "64.080000000000013"
        )
        assert result.components[2].unit_price.numeric_value == Decimal("1234.50")
        assert not any(context.flags.values())


@pytest.mark.parametrize(
    "raw,status",
    [
        ("1e", ValueStatus.INVALID),
        ("invalid", ValueStatus.INVALID),
        ("NaN", ValueStatus.NONFINITE),
        ("sNaN", ValueStatus.NONFINITE),
        ("Infinity", ValueStatus.NONFINITE),
    ],
)
@pytest.mark.parametrize("formula", [None, "F4"])
@pytest.mark.parametrize("trap", [True, False])
def test_invalid_and_nonfinite_values_preserve_status_under_caller_traps(
    raw, status, formula, trap
):
    from decimal import InvalidOperation, localcontext

    with localcontext() as context:
        context.traps[InvalidOperation] = trap
        context.clear_flags()
        before = context.copy()
        value = (
            parse(fixture(item(price_xml=cell("F5", raw=raw, formula=formula))))
            .components[0]
            .unit_price
        )
        assert value.status == status
        assert value.raw_lexeme == raw
        assert value.numeric_value is None
        assert context.traps == before.traps and context.flags == before.flags
