"""Figures the HEA table shows beside the formula, not part of it.

Total penawaran (HPB + HPJ) and TKDN gabungan, as the approved frontend
calculator (`decimal-calculator.ts`) reports them: TKDN gabungan is the HPB-
and HPJ-weighted TKDN, and is left out when HPB + HPJ is zero. Neither enters
HEA or the ranking; the Excel report shows them in the "Total" and "Gabungan"
columns.
"""

from dataclasses import dataclass
from decimal import (
    ROUND_HALF_UP,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    Underflow,
    localcontext,
)

from .models import SAMPLE_POLICY, CalculationPolicy


@dataclass(frozen=True, slots=True)
class ReportFigures:
    total: Decimal
    tkdn_gabungan: Decimal | None


def report_figures(
    hpb: Decimal,
    hpj: Decimal,
    tkdn_barang: Decimal,
    tkdn_jasa: Decimal,
    policy: CalculationPolicy = SAMPLE_POLICY,
) -> ReportFigures:
    """Confirmed, validated figures only; the same context as `calculate_vendor`."""
    with localcontext(
        Context(
            prec=policy.precision,
            rounding=ROUND_HALF_UP,
            Emin=-999999,
            Emax=999999,
            capitals=1,
            clamp=0,
            flags=[],
            traps=[InvalidOperation, DivisionByZero, Overflow, Underflow],
        )
    ):
        total = hpb + hpj
        combined = None if total == 0 else (hpb * tkdn_barang + hpj * tkdn_jasa) / total
    return ReportFigures(total, combined)
