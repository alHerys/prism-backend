"""Independent fictional table geometry and PDFs, never adapted internal values."""

import io

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.modules.hea.infrastructure.local_parser import Fragment
from app.modules.hea.infrastructure.pdf_worker import (
    CONFIGURATION,
    BudgetExceeded,
    RequiredStreams,
    extract_pdf,
)

RULES = tuple((x, 500, 690) for x in (270, 360, 450, 540, 630))


def parse_fragments(document_id, fragments):
    from app.modules.hea.infrastructure.local_parser import parse_fragments as parse

    return parse(document_id, fragments, RULES)


def table_fragments(locale="comma-group", *, repeated=False):
    percentage = "75.00%" if locale == "comma-group" else "75,00%"
    amount = "1,000" if locale == "comma-group" else "1.000"
    rows = [
        (750, [(20, "Form A5 Pernyataan Komitmen TKDN")]),
        (700, [(20, "Nama Penyedia Jasa"), (200, ":"), (215, "PT. Fictional Vendor")]),
        (670, [(300, "Dalam"), (390, "Luar"), (480, "Total"), (570, "%TKDN")]),
        (650, [(300, "a"), (390, "b"), (480, "c = a + b"), (570, "d = a / c")]),
        (630, [(20, "I Barang")]),
        (
            610,
            [
                (20, "Sub Jumlah"),
                (300, "750"),
                (390, "250"),
                (480, amount),
                (570, percentage),
            ],
        ),
        (590, [(20, "II Jasa")]),
        (
            570,
            [
                (20, "Sub Jumlah"),
                (300, "750"),
                (390, "250"),
                (480, amount),
                (570, percentage),
            ],
        ),
        (
            550,
            [
                (20, "III Jumlah Biaya Barang + Jasa"),
                (480, "2,000" if locale == "comma-group" else "2.000"),
            ],
        ),
        (
            530,
            [
                (20, "B Komponen Bukan Biaya"),
                (480, "1 25,000" if locale == "comma-group" else "1 25.000"),
            ],
        ),
        (
            510,
            [
                (20, "C Jumlah Nilai Penawaran"),
                (480, "127,000" if locale == "comma-group" else "127.000"),
            ],
        ),
    ]
    if repeated:
        rows.insert(5, (600, [(20, "Sub Jumlah"), (480, amount), (570, percentage)]))
    return tuple(Fragment(x, y, text) for y, cells in rows for x, text in cells)


def synthetic_pdf(fragments=None, pages=1, font_size=9):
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
    operations = [f"{x} 500 0.5 190 re f" for x, _, _ in RULES]
    for fragment in fragments or table_fragments():
        text = (
            fragment.text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        )
        operations.append(
            f"BT /F1 {font_size} Tf 1 0 0 1 {fragment.x} {fragment.y} Tm ({text}) Tj ET"
        )
    stream = DecodedStreamObject()
    stream.set_data("\n".join(operations).encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    for _ in range(pages - 1):
        writer.add_blank_page(width=650, height=800)
    output = io.BytesIO()
    writer.write(output)
    writer.close()
    return output.getvalue()


@pytest.mark.parametrize("locale", ("comma-group", "dot-group"))
def test_actual_columns_not_a_or_quoted_price(locale):
    outcome = parse_fragments("synthetic-id", table_fragments(locale))
    fields = outcome.payload
    assert fields.hpb.normalized_value == "1000"
    assert fields.hpj.normalized_value == "1000"
    assert fields.knb.normalized_value == "125000"
    assert fields.tkdn_barang.normalized_value == "0.75"
    assert fields.tkdn_jasa.normalized_value == "0.75"
    assert not outcome.notes
    for field in (fields.hpb, fields.hpj, fields.knb):
        assert field.source.document_id == "synthetic-id" and field.source.page == 1
    assert "Total c" in fields.hpb.source.raw_text
    assert "B Komponen Bukan Biaya" in fields.knb.source.raw_text


def test_positioned_pdf_adapter_matches_in_memory_geometry():
    assert (
        extract_pdf("synthetic", synthetic_pdf()).payload.hpb.normalized_value == "1000"
    )


def test_raw_split_digits_retained_and_c_excluded():
    field = parse_fragments("synthetic", table_fragments()).payload.knb
    assert field.raw_value == "1 25,000" and field.normalized_value == "125000"


def test_duplicate_subtotals_ambiguous_not_silently_newest():
    payload = parse_fragments("synthetic", table_fragments(repeated=True)).payload
    assert (
        payload.hpb.extraction_status == "AMBIGUOUS"
        and payload.hpb.normalized_value is None
    )


def test_missing_and_invalid_fields_are_null():
    fragments = tuple(f for f in table_fragments() if not (f.y == 530 and f.x == 480))
    fragments = tuple(
        Fragment(f.x, f.y, "garbled" if f.y == 610 and f.x == 480 else f.text)
        for f in fragments
    )
    outcome = parse_fragments("synthetic", fragments)
    assert outcome.payload.knb.extraction_status == "MISSING"
    assert outcome.payload.hpb.extraction_status == "INVALID"
    assert outcome.payload.hpb.normalized_value is None


def test_one_unit_discrepancy_is_review_note_not_tolerance():
    fragments = tuple(
        Fragment(f.x, f.y, "1,999" if f.y == 550 and f.x == 480 else f.text)
        for f in table_fragments()
    )
    outcome = parse_fragments("synthetic", fragments)
    assert outcome.payload.hpb.normalized_value == "1000"
    assert any(
        note.code == "SUBTOTAL_MISMATCH" and "III c=1,999" in note.source.raw_text
        for note in outcome.notes
    )


@pytest.mark.parametrize("case", ("unknown", "empty", "multipage"))
def test_unknown_layout_and_scans_are_missing_with_note(case):
    if case == "unknown":
        outcome = parse_fragments("synthetic", (Fragment(20, 700, "Unrecognized"),))
    elif case == "empty":
        outcome = parse_fragments("synthetic", ())
    else:
        outcome = extract_pdf("synthetic", synthetic_pdf(pages=2))
    assert all(
        getattr(outcome.payload, f).extraction_status == "MISSING"
        for f in ("hpb", "hpj", "tkdn_barang", "tkdn_jasa", "knb")
    )
    assert outcome.notes[0].code in ("UNSUPPORTED_LAYOUT", "TEXT_NOT_AVAILABLE")


def test_required_stream_aggregate_is_actual_and_deduplicated():
    budget = RequiredStreams()
    stream = DecodedStreamObject()
    stream.set_data(b"x" * 1024 * 1024)
    budget.visit(stream)
    budget.visit(stream)
    assert budget.total == 1024 * 1024
    for _ in range(3):
        other = DecodedStreamObject()
        other.set_data(b"x" * 1024 * 1024)
        budget.visit(other)
    excessive = DecodedStreamObject()
    excessive.set_data(b"x")
    with pytest.raises(BudgetExceeded):
        budget.visit(excessive)


def test_individual_and_page_budgets_fail():
    stream = DecodedStreamObject()
    stream.set_data(b"x" * (1024 * 1024 + 1))
    with pytest.raises(BudgetExceeded):
        RequiredStreams().visit(stream)
    with pytest.raises(BudgetExceeded):
        extract_pdf("synthetic", synthetic_pdf(pages=11))
    assert CONFIGURATION["zlib_maximum_output_length"] == 1024 * 1024
    assert CONFIGURATION["array_based_stream_maximum_output_length"] == 2 * 1024 * 1024
    assert CONFIGURATION["jbig2dec_binary"] is None


def test_title_and_duplicate_header_required():
    missing_title = tuple(f for f in table_fragments() if f.y != 750)
    hijacked = table_fragments() + (Fragment(480, 680, "Total"),)
    for fragments in (missing_title, hijacked):
        outcome = parse_fragments("synthetic", fragments)
        assert outcome.notes[0].code == "UNSUPPORTED_LAYOUT"
        assert outcome.payload.hpb.normalized_value is None


def test_span_crossing_column_is_never_a_value():
    fragments = tuple(
        Fragment(f.x, f.y, f.text, 560 if f.y == 610 and f.x == 480 else None)
        for f in table_fragments()
    )
    assert parse_fragments("synthetic", fragments).payload.hpb.normalized_value is None


def test_independent_numbers_and_arbitrary_digit_spaces_are_not_combined():
    fragments = tuple(f for f in table_fragments() if not (f.y == 610 and f.x == 480))
    fragments += (Fragment(480, 610, "12", 490, 1), Fragment(492, 610, "34", 505, 2))
    assert parse_fragments("synthetic", fragments).payload.hpb.normalized_value is None
    spaced = tuple(
        Fragment(f.x, f.y, "123 456" if f.y == 530 else f.text)
        for f in table_fragments()
    )
    assert parse_fragments("synthetic", spaced).payload.knb.normalized_value is None


def test_exact_sum_does_not_round_under_default_decimal_context():
    from decimal import Decimal

    from app.modules.hea.infrastructure.local_parser import _exact_sum

    assert _exact_sum(Decimal("9" * 64), Decimal(1)) == Decimal("1" + "0" * 64)


def test_operation_and_pre_retention_text_budgets(monkeypatch):
    from app.modules.hea.infrastructure.pdf_worker import (
        BoundedTextStateManager,
        bounded_operations,
    )

    with pytest.raises(BudgetExceeded):
        list(bounded_operations((([], b"n") for _ in range(20001)), {}, {}, []))
    from types import SimpleNamespace

    from pypdf._text_extraction._layout_mode._text_state_manager import TextStateManager

    monkeypatch.setattr(
        TextStateManager,
        "text_state_params",
        lambda self, value: SimpleNamespace(text=""),
    )
    manager = BoundedTextStateManager()
    # Empty operations still occupy helper lists and must be bounded.
    with pytest.raises(BudgetExceeded):
        for _ in range(5001):
            manager.text_state_params()


def test_form_is_unsupported_but_image_is_inert():
    from app.modules.hea.infrastructure.pdf_worker import (
        UnsupportedForm,
        bounded_operations,
    )

    image = DictionaryObject({NameObject("/Subtype"): NameObject("/Image")})
    form = DictionaryObject({NameObject("/Subtype"): NameObject("/Form")})
    resources = {"/XObject": {"/Logo": image, "/Form": form}}
    assert len(list(bounded_operations([(["/Logo"], b"Do")], resources, {}, []))) == 1
    with pytest.raises(UnsupportedForm):
        list(bounded_operations([(["/Form"], b"Do")], resources, {}, []))


def test_numeric_token_cap_is_technical_failure():
    fragments = tuple(
        Fragment(f.x, f.y, "9" * 65 if f.y == 610 and f.x == 480 else f.text)
        for f in table_fragments()
    )
    with pytest.raises(BudgetExceeded):
        parse_fragments("synthetic", fragments)


def test_actual_required_font_and_form_streams_contribute_to_aggregate():
    from pypdf.generic import ArrayObject

    def stream():
        item = DecodedStreamObject()
        item.set_data(b"x" * 1024 * 1024)
        return item

    fonts = DictionaryObject(
        {
            NameObject("/FontFile"): stream(),
            NameObject("/ToUnicode"): stream(),
            NameObject("/Encoding"): stream(),
        }
    )
    form = stream()
    form[NameObject("/Subtype")] = NameObject("/Form")
    page = DictionaryObject(
        {
            NameObject("/Contents"): ArrayObject([stream()]),
            NameObject("/Resources"): DictionaryObject(
                {
                    NameObject("/Font"): DictionaryObject({NameObject("/F1"): fonts}),
                    NameObject("/XObject"): DictionaryObject({NameObject("/F2"): form}),
                }
            ),
        }
    )
    with pytest.raises(BudgetExceeded):
        RequiredStreams().visit(page)


def test_separate_identical_pdf_text_operations_are_not_one_number():
    fragments = tuple(f for f in table_fragments() if not (f.x == 480 and f.y == 610))
    fragments += (Fragment(480, 610, "12"), Fragment(493, 610, "12"))
    outcome = extract_pdf("fictional", synthetic_pdf(fragments))
    assert outcome.payload.hpb.normalized_value is None
    assert outcome.payload.hpj.normalized_value == "1000"


def test_percentage_outside_table_border_is_not_a_value():
    fragments = tuple(
        Fragment(700 if f.x == 570 and f.y == 610 else f.x, f.y, f.text)
        for f in table_fragments()
    )
    assert (
        parse_fragments("fictional", fragments).payload.tkdn_barang.normalized_value
        is None
    )
