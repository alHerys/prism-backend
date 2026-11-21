"""Review rules for Form A5, the same as the frontend applies them.

Nothing here is a new rule. The values a review starts from, the check on a
correction, the totals computed from the Komponen Biaya table, and the warnings
follow `cost-components.ts`, `review.ts` and `a5-intelligence.ts` of the
frontend, and DEC-023:

- Biaya Dalam Negeri, Biaya Luar Negeri and KNB are source figures. Each line's
  Biaya Total, the sub jumlah, jumlah barang dan jasa and Jumlah Nilai
  Penawaran are computed; printed totals are kept for comparison.
- With a table, HPB and HPJ are the computed sub jumlah Barang and Jasa.
- A printed total more than Rp5 off the computed one gives a warning.
- A correction may change only Biaya Dalam Negeri and Biaya Luar Negeri of the
  table the document printed; the table cannot be added or dropped.
- A table with a figure left unread, or without lines, is not used; review goes
  on with the five figures and a warning.

Arithmetic is exact `Decimal` addition; nothing is rounded.
"""

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

A5_FIGURES = ("hpb", "hpj", "knb", "tkdn_barang", "tkdn_jasa")
SECTIONS = ("goods", "services")
COLUMNS = ("domestic", "foreign", "total")
# DEC-023, a team decision (HEA-Q03).
SILENT_GAP = Decimal(5)
UNREADABLE_TABLE = "Tabel Komponen Biaya belum dapat dibaca; periksa Form A5."
_NUMBER = re.compile(r"(?:\d+(?:\.\d+)?|\.\d+)")
_RATIO = re.compile(r"(?:0(?:\.\d+)?|1(?:\.0+)?)")
_NAME_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


class ReviewRuleError(ValueError):
    """A review the rules refuse. `code` is safe to show and log."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def text(value: Decimal) -> str:
    """A decimal as the pages write it: no exponent, no trailing zeros."""
    out = format(value, "f")
    if "." in out:
        out = out.rstrip("0").rstrip(".")
    return out or "0"


def _normalize(raw: str) -> str:
    """`normalize` of the frontend: the same number always reads the same."""
    return text(Decimal(raw.strip()))


def parse_amount(raw: object, *, ratio: bool = False) -> Decimal:
    """A nonnegative decimal string; a TKDN figure is a ratio from 0 to 1."""
    if (
        not isinstance(raw, str)
        or len(raw) > 80
        or not _NUMBER.fullmatch(raw.strip())
        or (ratio and not _RATIO.fullmatch(_normalize(raw)))
    ):
        raise ReviewRuleError("INVALID_VALUE")
    return Decimal(raw.strip())


@dataclass(frozen=True)
class CostLine:
    name: str
    domestic: Decimal
    foreign: Decimal
    # Biaya Total as printed.
    total: Decimal


@dataclass(frozen=True)
class CostTotal:
    domestic: Decimal
    foreign: Decimal
    total: Decimal


@dataclass(frozen=True)
class CostTable:
    goods: tuple[CostLine, ...]
    services: tuple[CostLine, ...]
    # Printed sub jumlah Barang, Jasa and jumlah barang dan jasa.
    printed_goods: CostTotal
    printed_services: CostTotal
    printed_combined: CostTotal
    printed_offer_total: Decimal


@dataclass(frozen=True)
class FormA5Values:
    """Five figures (None while unread and not yet typed) and the optional table."""

    hpb: Decimal | None
    hpj: Decimal | None
    knb: Decimal | None
    tkdn_barang: Decimal | None
    tkdn_jasa: Decimal | None
    table: CostTable | None = None

    def complete(self) -> bool:
        return all(getattr(self, f) is not None for f in A5_FIGURES)


# --- reading -----------------------------------------------------------------


def _line(raw: Any) -> CostLine:
    if not isinstance(raw, dict):
        raise ReviewRuleError("INVALID_TABLE")
    name = raw.get("name")
    if (
        not isinstance(name, str)
        or not name.strip()
        or len(name) > 200
        or _NAME_CONTROL.search(name)
    ):
        raise ReviewRuleError("INVALID_TABLE")
    return CostLine(name, *(parse_amount(raw.get(c)) for c in COLUMNS))


def _total(raw: Any) -> CostTotal:
    if not isinstance(raw, dict):
        raise ReviewRuleError("INVALID_TABLE")
    return CostTotal(*(parse_amount(raw.get(c)) for c in COLUMNS))


def read_table(raw: Any) -> CostTable:
    """A table sent by the page: plain decimal strings, as in data-contracts §5.1
    without the evidence wrapper."""
    if not isinstance(raw, dict) or not isinstance(raw.get("printed"), dict):
        raise ReviewRuleError("INVALID_TABLE")
    goods, services = raw.get("goods"), raw.get("services")
    if not isinstance(goods, list) or not isinstance(services, list):
        raise ReviewRuleError("INVALID_TABLE")
    if len(goods) > 200 or len(services) > 200:
        raise ReviewRuleError("INVALID_TABLE")
    printed = raw["printed"]
    return CostTable(
        goods=tuple(_line(x) for x in goods),
        services=tuple(_line(x) for x in services),
        printed_goods=_total(printed.get("goods")),
        printed_services=_total(printed.get("services")),
        printed_combined=_total(printed.get("combined")),
        printed_offer_total=parse_amount(printed.get("offer_total")),
    )


def _evidence_values(raw: Any) -> Any:
    """Replaces each `{value, quote, page}` of a stored candidate table by its value."""
    if isinstance(raw, dict):
        if set(raw) == {"value", "quote", "page"}:
            return raw["value"]
        return {k: _evidence_values(v) for k, v in raw.items()}
    if isinstance(raw, list):
        return [_evidence_values(x) for x in raw]
    return raw


def candidate_values(
    candidate: dict[str, Any] | None,
) -> tuple[FormA5Values, list[str]]:
    """What a review starts from: the candidate figures, its table when every
    figure of it was read, and the warnings that adds."""
    if candidate is None:
        return FormA5Values(None, None, None, None, None), []
    figures = {}
    for field in A5_FIGURES:
        value = (candidate.get(field) or {}).get("value")
        figures[field] = None if value is None else Decimal(value)
    warnings: list[str] = []
    table = None
    if candidate.get("komponen_biaya") is not None:
        try:
            table = read_table(_evidence_values(candidate["komponen_biaya"]))
            if not table.goods and not table.services:
                raise ReviewRuleError("INVALID_TABLE")
        except ReviewRuleError, TypeError, AttributeError:
            table = None
            warnings.append(UNREADABLE_TABLE)
    return FormA5Values(**figures, table=table), warnings


# --- computing ---------------------------------------------------------------


Where = (
    tuple[Literal["line"], str, int]
    | tuple[Literal["subtotal"], str, str]
    | tuple[Literal["combined"], str]
    | tuple[Literal["offerTotal"]]
)


@dataclass(frozen=True)
class CostDifference:
    where: Where
    printed: Decimal
    computed: Decimal

    @property
    def gap(self) -> Decimal:
        return abs(self.printed - self.computed)


def _subtotal(lines: tuple[CostLine, ...]) -> CostTotal:
    domestic = sum((x.domestic for x in lines), Decimal(0))
    foreign = sum((x.foreign for x in lines), Decimal(0))
    return CostTotal(domestic, foreign, domestic + foreign)


def computed_totals(table: CostTable) -> tuple[CostTotal, CostTotal, CostTotal]:
    goods, services = _subtotal(table.goods), _subtotal(table.services)
    combined = CostTotal(
        goods.domestic + services.domestic,
        goods.foreign + services.foreign,
        goods.total + services.total,
    )
    return goods, services, combined


def cost_differences(table: CostTable, knb: Decimal) -> list[CostDifference]:
    """Printed totals that differ from the computed ones, in printed order."""
    goods, services, combined = computed_totals(table)
    computed = {"goods": goods, "services": services}
    printed = {"goods": table.printed_goods, "services": table.printed_services}
    found: list[CostDifference] = []

    def compare(where: Where, a: Decimal, b: Decimal) -> None:
        if a != b:
            found.append(CostDifference(where, a, b))

    for section in SECTIONS:
        for index, line in enumerate(getattr(table, section)):
            compare(("line", section, index), line.total, line.domestic + line.foreign)
        for column in COLUMNS:
            compare(
                ("subtotal", section, column),
                getattr(printed[section], column),
                getattr(computed[section], column),
            )
    for column in COLUMNS:
        compare(
            ("combined", column),
            getattr(table.printed_combined, column),
            getattr(combined, column),
        )
    compare(("offerTotal",), table.printed_offer_total, combined.total + knb)
    return found


_COLUMN_LABELS = {
    "domestic": "Biaya Dalam Negeri",
    "foreign": "Biaya Luar Negeri",
    "total": "Biaya Total",
}
_SECTION_LABELS = {"goods": "Barang", "services": "Jasa"}


def _label(table: CostTable, where: Where) -> str:
    if where[0] == "line":
        name = getattr(table, where[1])[where[2]].name
        return "Biaya Total " + re.sub(r"\s+", " ", name).strip()
    if where[0] == "subtotal":
        return f"{_COLUMN_LABELS[where[2]]} sub jumlah {_SECTION_LABELS[where[1]]}"
    if where[0] == "combined":
        return f"{_COLUMN_LABELS[where[1]]} jumlah barang dan jasa"
    return "Jumlah Nilai Penawaran"


def rupiah(amount: Decimal) -> str:
    whole, _, fraction = text(amount).partition(".")
    grouped = re.sub(r"\B(?=(\d{3})+(?!\d))", ".", whole)
    return f"Rp{grouped}{',' + fraction if fraction else ''}"


def cost_difference_warnings(values: FormA5Values) -> list[str]:
    """One warning per printed total more than Rp5 off the computed one."""
    table = values.table
    if table is None:
        return []
    knb = values.knb if values.knb is not None else Decimal(0)
    return [
        f"{_label(table, d.where)}: tercetak {rupiah(d.printed)}, "
        f"hasil hitung {rupiah(d.computed)}."
        for d in cost_differences(table, knb)
        if d.gap > SILENT_GAP
    ]


def reconciled(values: FormA5Values) -> FormA5Values:
    """With a table, HPB and HPJ are its computed sub jumlah."""
    if values.table is None:
        return values
    goods, services, _ = computed_totals(values.table)
    return FormA5Values(
        hpb=goods.total,
        hpj=services.total,
        knb=values.knb,
        tkdn_barang=values.tkdn_barang,
        tkdn_jasa=values.tkdn_jasa,
        table=values.table,
    )


def _printed_figures(table: CostTable | None) -> Any:
    if table is None:
        return None
    return (
        tuple(tuple((x.name, x.total) for x in getattr(table, s)) for s in SECTIONS),
        table.printed_goods,
        table.printed_services,
        table.printed_combined,
        table.printed_offer_total,
    )


def ensure_printed_table(candidate: FormA5Values, values: FormA5Values) -> None:
    """Only Biaya Dalam Negeri and Biaya Luar Negeri of the printed table change."""
    if _printed_figures(candidate.table) != _printed_figures(values.table):
        raise ReviewRuleError("PRINTED_TABLE")


def same_values(a: FormA5Values, b: FormA5Values) -> bool:
    """Decimal equality ignores trailing zeros, as `normalize` does on the page."""
    return a == b


def review_warnings(extracted: list[str], values: FormA5Values) -> list[str]:
    """The warnings a Form A5 carries with these values: those from extraction,
    then its cost differences."""
    return [*extracted, *cost_difference_warnings(values)]
