"""Explicit Form A5 table reader. Coordinates select cells; no financial decision."""

import re
from dataclasses import dataclass
from decimal import Decimal, localcontext

from ..contracts.diagnostics import ExtractionNote, ExtractionOutcome
from ..contracts.extraction import A5_FIELDS, FormA5ExtractionPayload, SourceLocation
from .parser_limits import BudgetExceeded

FIELD_LABELS = {
    "hpb": "I BARANG Sub Jumlah / Total c",
    "hpj": "II JASA Sub Jumlah / Total c",
    "tkdn_barang": "I BARANG Sub Jumlah / % TKDN d",
    "tkdn_jasa": "II JASA Sub Jumlah / % TKDN d",
    "knb": "B Komponen Bukan Biaya / c",
}

PARSER_VERSION = "local-form-a5-text-v1/pypdf-6.19.0"


@dataclass(frozen=True)
class Fragment:
    x: float
    y: float
    text: str
    end_x: float | None = None
    operation_id: int | None = None


@dataclass(frozen=True)
class Row:
    y: float
    fragments: tuple[Fragment, ...]

    @property
    def text(self):
        return " ".join(text for _, text in _chunks(self))


def _chunks(row: Row) -> tuple[tuple[float, str], ...]:
    result = []
    end = None
    for f in row.fragments:
        text = f.text.replace("\u00a0", " ")
        if result and end is not None and f.x - end <= 2.5:
            x, previous = result[-1]
            result[-1] = (x, previous + text)
        else:
            result.append((f.x, text))
        end = f.end_x
    return tuple((x, text.strip()) for x, text in result if text.strip())


def rows_from_fragments(fragments: tuple[Fragment, ...]) -> tuple[Row, ...]:
    rows: list[list[Fragment]] = []
    for fragment in sorted(fragments, key=lambda f: (-f.y, f.x)):
        if not fragment.text.strip():
            continue
        if rows and abs(rows[-1][0].y - fragment.y) <= 2:
            rows[-1].append(fragment)
        else:
            rows.append([fragment])
    return tuple(Row(row[0].y, tuple(sorted(row, key=lambda f: f.x))) for row in rows)


def missing_outcome(document_id: str, code: str) -> ExtractionOutcome:
    return ExtractionOutcome(
        payload=FormA5ExtractionPayload(
            **{
                field: {
                    "raw_value": None,
                    "normalized_value": None,
                    "extraction_status": "MISSING",
                }
                for field in A5_FIELDS
            }
        ),
        notes=(
            ExtractionNote(
                code=code,
                field="document",
                source=SourceLocation(document_id=document_id),
            ),
        ),
    )


def _normalize(raw: str, locale: str, *, percent=False) -> str:
    # Digit spaces can occur inside a single cell. Never join across columns.
    token = re.sub(r"\s+", "", raw)
    if len(raw) > 64 or not token:
        raise ValueError
    if percent:
        if not token.endswith("%"):
            raise ValueError
        token = token[:-1]
    group, decimal = (",", ".") if locale == "comma-group" else (".", ",")
    if re.search(r"[0-9]\s+[0-9]", raw):
        # Admit only a split first thousands group, never arbitrary adjacent numbers.
        first = raw.split(group, 1)[0]
        if group not in raw or len(re.sub(r"\s+", "", first)) > 3:
            raise ValueError
    integer = rf"(?:[0-9]+|[0-9]{{1,3}}(?:{re.escape(group)}[0-9]{{3}})+)"
    if not re.fullmatch(integer + rf"(?:{re.escape(decimal)}[0-9]+)?", token):
        raise ValueError
    normalized = token.replace(group, "").replace(decimal, ".")
    with localcontext() as context:
        context.prec = 100
        value = Decimal(normalized)
        if percent:
            value /= Decimal(100)
        return format(value, "f")


def _exact_sum(left: Decimal, right: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = 200
        return left + right


def _cell(row: Row, left: float, right: float) -> str | None:
    touching = [f for f in row.fragments if f.x < right and (f.end_x or f.x) >= left]
    if any(f.x < left or (f.end_x is not None and f.end_x > right) for f in touching):
        return None
    numeric = [f for f in touching if f.text.strip()]
    groups = {f.operation_id for f in numeric if f.operation_id is not None}
    if len(groups) > 1:
        return None
    return "".join(f.text for f in numeric).strip() if numeric else None


def parse_fragments(
    document_id: str,
    fragments: tuple[Fragment, ...],
    rules: tuple[tuple[float, float, float], ...] = (),
) -> ExtractionOutcome:
    if not fragments:
        return missing_outcome(document_id, "TEXT_NOT_AVAILABLE")
    rows = rows_from_fragments(fragments)
    if not any("forma5" in re.sub(r"\s+", "", row.text).casefold() for row in rows):
        return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
    formulas = [
        row
        for row in rows
        if "c=a+b" in re.sub(r"\s+", "", row.text).casefold()
        and "d=a/c" in re.sub(r"\s+", "", row.text).casefold()
    ]
    if len(formulas) != 1:
        return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
    formula = formulas[0]
    if not any(
        row.y > formula.y
        and re.sub(r"\s+", "", row.text).casefold().startswith("forma5")
        for row in rows
    ):
        return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
    if formula is None:
        return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
    anchors = {}
    for row in rows:
        if row.y < formula.y or row.y > formula.y + 50:
            continue
        for x, text in _chunks(row):
            compact = re.sub(r"\s+", "", text).casefold()
            if compact in ("dalam", "dalamnegeri"):
                if "a" in anchors:
                    return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
                anchors["a"] = x
            if compact in ("luar", "luarnegeri"):
                if "b" in anchors:
                    return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
                anchors["b"] = x
            if compact in ("total", "biayatotal"):
                if "c" in anchors:
                    return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
                anchors["c"] = x
            if compact.startswith("%"):
                if "d" in anchors:
                    return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
                anchors["d"] = x
    if set(anchors) != {"a", "b", "c", "d"}:
        return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
    anchors = tuple(anchors[k] for k in "abcd")
    if list(anchors) != sorted(anchors):
        return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
    a, b, c, d = anchors
    # Heading markers are left aligned; financial cells can be right aligned.
    # Boundaries begin at midpoints between the actual neighboring headings.
    if not rules:
        return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
    separators = []
    for low, high in ((a, b), (b, c), (c, d)):
        candidates = sorted(
            {
                round(x, 1)
                for x, bottom, top in rules
                if low < x < high and bottom <= formula.y <= top
            }
        )
        if not candidates or candidates[-1] - candidates[0] > 2:
            return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
        separators.append(sum(candidates) / len(candidates))
    boundaries = tuple(separators)
    left_rules = [x for x, bottom, top in rules if x < a and bottom <= formula.y <= top]
    if not left_rules:
        return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
    a_left = max(left_rules)
    right_rules = [
        x for x, bottom, top in rules if x > d and bottom <= formula.y <= top
    ]
    if not right_rules:
        return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
    d_right = min(right_rules)
    found = {field: [] for field in A5_FIELDS}
    subtotal_rows = []
    combined = []
    quoted = []
    section = None
    vendor = None
    sections = [re.sub(r"\s+", "", r.text).casefold() for r in rows if r.y < formula.y]
    goods = [i for i, label in enumerate(sections) if re.match(r"^i\.?barang", label)]
    services = [i for i, label in enumerate(sections) if re.match(r"^ii\.?jasa", label)]
    if len(goods) != 1 or len(services) != 1 or goods[0] >= services[0]:
        return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
    for row in rows:
        text = row.text
        label = re.sub(r"\s+", "", text).strip().casefold()
        if "namapenyediajasa" in label:
            vendor = text.split(":", 1)[-1].strip() if ":" in text else None
        if re.match(r"^i\.?barang", label):
            section = "goods"
        elif re.match(r"^ii\.?jasa", label):
            section = "services"
        elif re.match(r"^iii\.?jumlah", label):
            section = None
            combined.append(row)
        if re.search(r"subjumlah", label) and section:
            fields = (
                ("hpb", "tkdn_barang") if section == "goods" else ("hpj", "tkdn_jasa")
            )
            found[fields[0]].append(
                (_cell(row, boundaries[1], boundaries[2]), row, False)
            )
            found[fields[1]].append((_cell(row, boundaries[2], d_right), row, True))
            subtotal_rows.append(row)
        if re.match(r"^b\.?komponenbukanbiaya", label):
            found["knb"].append((_cell(row, boundaries[1], boundaries[2]), row, False))
        if re.match(r"^c\.?jumlahnilaipenawaran", label):
            quoted.append(row)
    # Establish the admitted locale from actual percentage punctuation; do not use
    # vendor names, filenames, language or an undocumented default.
    percentages = [
        raw
        for field in ("tkdn_barang", "tkdn_jasa")
        for raw, _, _ in found[field]
        if raw
    ]
    locales = set()
    for raw in percentages:
        token = re.sub(r"\s+", "", raw)
        if re.fullmatch(r"[0-9]+\.[0-9]+%", token):
            locales.add("comma-group")
        elif re.fullmatch(r"[0-9]+,[0-9]+%", token):
            locales.add("dot-group")
    locale = next(iter(locales)) if len(locales) == 1 else None
    values = {}
    notes = []
    for field in A5_FIELDS:
        matches = found[field]
        if not matches or not matches[0][0]:
            values[field] = {
                "raw_value": None,
                "normalized_value": None,
                "extraction_status": "MISSING",
            }
            continue
        raw, row, percent = matches[0]
        if len(raw) > 64:
            raise BudgetExceeded
        source = SourceLocation(
            document_id=document_id,
            page=1,
            raw_text=f"{FIELD_LABELS[field]}: {raw}"[:1024],
        )
        status = "AMBIGUOUS" if len(matches) > 1 or locale is None else "EXTRACTED"
        normalized = None
        if status == "EXTRACTED":
            try:
                normalized = _normalize(raw, locale, percent=percent)
            except ValueError:
                status = "INVALID"
        values[field] = {
            "raw_value": raw,
            "normalized_value": normalized,
            "extraction_status": status,
            "source": source,
        }

    def amounts(row):
        if locale is None:
            return None
        raw = [
            _cell(row, a_left, boundaries[0]),
            _cell(row, boundaries[0], boundaries[1]),
            _cell(row, boundaries[1], boundaries[2]),
        ]
        try:
            return tuple(Decimal(_normalize(value, locale)) for value in raw)
        except ValueError, TypeError:
            return None

    for row in subtotal_rows:
        numbers = amounts(row)
        if numbers and _exact_sum(numbers[0], numbers[1]) != numbers[2]:
            notes.append(
                ExtractionNote(
                    code="SUBTOTAL_MISMATCH",
                    field="subtotal",
                    source=SourceLocation(
                        document_id=document_id,
                        page=1,
                        raw_text=(
                            f"a={_cell(row, a_left, boundaries[0])}; "
                            f"b={_cell(row, boundaries[0], boundaries[1])}; "
                            f"c={_cell(row, boundaries[1], boundaries[2])}"
                        )[:1024],
                    ),
                )
            )
    if len(combined) == 1 and locale is not None:
        row = combined[0]
        raw = _cell(row, boundaries[1], boundaries[2])
        try:
            total = Decimal(_normalize(raw, locale))
            hpb = values["hpb"]["normalized_value"]
            hpj = values["hpj"]["normalized_value"]
            if (
                hpb is not None
                and hpj is not None
                and _exact_sum(Decimal(hpb), Decimal(hpj)) != total
            ):
                notes.append(
                    ExtractionNote(
                        code="SUBTOTAL_MISMATCH",
                        field="subtotal",
                        source=SourceLocation(
                            document_id=document_id,
                            page=1,
                            raw_text=f"HPB={hpb}; HPJ={hpj}; III c={raw}"[:1024],
                        ),
                    )
                )
            if len(quoted) == 1 and values["knb"]["normalized_value"] is not None:
                quote = _cell(quoted[0], boundaries[1], boundaries[2])
                if _exact_sum(
                    total, Decimal(values["knb"]["normalized_value"])
                ) != Decimal(_normalize(quote, locale)):
                    notes.append(
                        ExtractionNote(
                            code="SUBTOTAL_MISMATCH",
                            field="subtotal",
                            source=SourceLocation(
                                document_id=document_id,
                                page=1,
                                raw_text=(
                                    f"III c={raw}; B={values['knb']['raw_value']}; "
                                    f"C={quote}"
                                )[:1024],
                            ),
                        )
                    )
        except ValueError, TypeError:
            notes.append(ExtractionNote(code="SUBTOTAL_UNREADABLE", field="subtotal"))
    return ExtractionOutcome(
        payload=FormA5ExtractionPayload(**values, detected_vendor_name=vendor),
        notes=tuple(notes),
    )
