"""Reads synthetic Form A5 PDFs through Gemini and compares every field with the
values the frontend's synthetic fixtures printed. A development check, not a
test: it needs PRISM_GEMINI_API_KEY (from the environment or `.env`) and sends
the PDFs to Gemini.

Only the public synthetic files of `frontend/public/files` are accepted; a path
inside `data-pertamina` is refused.

    .venv/bin/python -m scripts.check_gemini_form_a5 ../../frontend/public/files
"""

import argparse
import asyncio
import sys
import time
from decimal import Decimal
from pathlib import Path

from app.core.config import Settings
from app.modules.extraction.contracts import ExtractionFailed, FormA5Candidate
from app.modules.extraction.providers.gemini import GeminiProvider

M = 1_000_000
GOODS = ("Bahan Baku / Material Langsung", "Barang Jadi / Peralatan")
SERVICES = (
    "Manajemen Proyek dan Perekayasaan",
    "Alat Kerja dan Fasilitas Kerja",
    "Konstruksi dan Fabrikasi",
    "Jasa Umum",
)


def row(domestic, foreign, total=None):
    """Amounts in millions of rupiah, as printed, into decimal text."""
    amounts = [Decimal(str(x)) for x in (domestic, foreign)]
    amounts.append(sum(amounts) if total is None else Decimal(str(total)))
    return tuple(format(x * M, "f").split(".")[0] for x in amounts)


def table(goods, services, printed_goods, printed_services, combined, offer):
    return {
        "goods": [(name, row(*a)) for name, a in zip(GOODS, goods, strict=True)],
        "services": [
            (name, row(*a)) for name, a in zip(SERVICES, services, strict=True)
        ],
        "printed_goods": row(*printed_goods),
        "printed_services": row(*printed_services),
        "combined": row(*combined),
        "offer_total": format(Decimal(str(offer)) * M, "f").split(".")[0],
    }


# Printed values of the synthetic Form A5 (frontend fixtures/synthetic/data.ts).
EXPECTED = {
    "Form-A5-Cakra-Embun.pdf": {
        "vendor_name": "PT Cakra Embun Instalasi Pemadam Api dan Sistem Alarm "
        "Kebakaran Terpadu",
        "hpb": "3800000000",
        "hpj": "3650000000",
        "knb": "110000000",
        "tkdn_barang": "0.52",
        "tkdn_jasa": "0.47",
        "table": table(
            [(1026, 574), (950, 1250)],
            [(345, 155), (210.5, 489.5), (940, 960), (220, 330)],
            (1976, 1824),
            (1715.5, 1934.5),
            (3691.5, 3758.5),
            7560,
        ),
    },
    "Form-A5-Sigap-Rimbawan.pdf": {
        "vendor_name": "PT Sigap Rimbawan Proteksi Kebakaran dan Rekayasa "
        "Keselamatan Industri",
        "hpb": "4200000000",
        "hpj": "3100000000",
        "knb": "140000000",
        "tkdn_barang": "0.36",
        "tkdn_jasa": "0.34",
        "table": table(
            [(612, 1188), (900, 1500)],
            [(260, 170), (144, 476), (510, 1140), (140, 260)],
            (1512, 2688),
            (1054, 2046),
            (2566, 4734),
            7440,
        ),
    },
    # Indonesian number style; Sub Jumlah Jasa misprinted by Rp10.000.
    "Form-A5-Arunika-Pelita-Safetindo.pdf": {
        "vendor_name": "PT Arunika Pelita Safetindo",
        "hpb": "4050000000",
        "hpj": "3020010000",
        "knb": "150000000",
        "tkdn_barang": "0.33",
        "tkdn_jasa": "0.36",
        "table": table(
            [(586.5, 1113.5), (750, 1600)],
            [(252, 168), (165.2, 454.8), (520, 1010), (150, 300)],
            (1336.5, 2713.5),
            (1087.2, 1932.8, 3020.01),
            (2423.7, 4646.3, 7070.01),
            7220.01,
        ),
    },
    # HPJ Rp0: every Jasa cell prints "-".
    "Form-A5-Daya-Lentera-Kencana.pdf": {
        "vendor_name": "PT Daya Lentera Kencana",
        "hpb": "3860000000",
        "hpj": "0",
        "knb": "64000000",
        "tkdn_barang": "0.32",
        "tkdn_jasa": "0",
        "table": table(
            [(395.2, 324.8), (840, 2300)],
            [(0, 0)] * 4,
            (1235.2, 2624.8),
            (0, 0),
            (1235.2, 2624.8),
            3924,
        ),
    },
    # No Komponen Biaya lines, and no text layer.
    "Form-A5-Rimba-Arus-Elektrindo.pdf": {
        "vendor_name": "PT Rimba Arus Elektrindo",
        "hpb": "3720000000",
        "hpj": "210000000",
        "knb": "58000000",
        "tkdn_barang": "0.28",
        "tkdn_jasa": "0.42",
        "table": None,
    },
}


def _same_name(a: str | None, b: str) -> bool:
    return a is not None and " ".join(a.split()).casefold() == b.casefold()


def compare(candidate: FormA5Candidate, expected: dict) -> list[tuple[str, bool, str]]:
    checks: list[tuple[str, bool, str]] = []

    def check(field: str, got, want) -> None:
        checks.append((field, got == want, f"got {got!r}, expected {want!r}"))

    checks.append(
        (
            "vendor_name",
            _same_name(candidate.vendor_name, expected["vendor_name"]),
            f"got {candidate.vendor_name!r}",
        )
    )
    for field in ("hpb", "hpj", "knb", "tkdn_barang", "tkdn_jasa"):
        evidence = getattr(candidate, field)
        check(field, evidence.value, expected[field])
        check(f"{field}.page", evidence.page, 1)
    read, want = candidate.komponen_biaya, expected["table"]
    if want is None:
        check("komponen_biaya", read is None, True)
        return checks
    check("komponen_biaya present", read is not None, True)
    if read is None:
        return checks
    for section in ("goods", "services"):
        lines = getattr(read, section)
        check(f"{section} lines", len(lines), len(want[section]))
        for i, (line, (name, amounts)) in enumerate(
            zip(lines, want[section], strict=False)
        ):
            checks.append(
                (f"{section}[{i}].name", _same_name(line.name, name), line.name)
            )
            got = (line.domestic.value, line.foreign.value, line.total.value)
            check(f"{section}[{i}] amounts", got, amounts)
    for key, total in (
        ("printed_goods", read.printed.goods),
        ("printed_services", read.printed.services),
        ("combined", read.printed.combined),
    ):
        check(
            key,
            (total.domestic.value, total.foreign.value, total.total.value),
            want[key],
        )
    check("offer_total", read.printed.offer_total.value, want["offer_total"])
    return checks


async def main(folder: Path, names: list[str]) -> int:
    if "data-pertamina" in str(folder.resolve()):
        print("Refused: only synthetic files may be sent.", file=sys.stderr)
        return 2
    settings = Settings()
    key = settings.gemini_api_key.get_secret_value()
    if not key:
        print("PRISM_GEMINI_API_KEY is not set; nothing sent.", file=sys.stderr)
        return 2
    provider = GeminiProvider(
        key,
        settings.gemini_model,
        thinking_level=settings.gemini_thinking_level,
        attempt_seconds=settings.gemini_attempt_seconds,
        deadline_seconds=settings.gemini_deadline_seconds,
        max_attempts=settings.gemini_max_attempts,
    )
    print(f"model {settings.gemini_model}, thinking {settings.gemini_thinking_level!r}")
    wrong = 0
    for name in names:
        content = (folder / name).read_bytes()
        started = time.monotonic()
        try:
            output = await provider.extract(content)
        except ExtractionFailed as failure:
            print(
                f"\n{name}: FAILED {failure.code} ({time.monotonic() - started:.1f} s)"
            )
            wrong += 1
            continue
        seconds = time.monotonic() - started
        checks = compare(output.candidate, EXPECTED[name])
        bad = [c for c in checks if not c[1]]
        wrong += len(bad)
        print(
            f"\n{name}: {len(checks) - len(bad)}/{len(checks)} correct, {seconds:.1f} s"
        )
        for warning in output.warnings:
            print(f"  warning: {warning}")
        for field, ok, detail in checks:
            if not ok:
                print(f"  WRONG {field}: {detail}")
    return 1 if wrong else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Read synthetic Form A5 PDFs through Gemini."
    )
    parser.add_argument("folder", type=Path, help="frontend/public/files")
    parser.add_argument("names", nargs="*", default=list(EXPECTED))
    arguments = parser.parse_args()
    unknown = [n for n in arguments.names if n not in EXPECTED]
    if unknown:
        parser.error(f"no expected values for {', '.join(unknown)}")
    sys.exit(asyncio.run(main(arguments.folder, arguments.names)))
