"""The accuracy run, from the backend folder:

    .venv/bin/python -m scripts.spreadsheet_accuracy uji-alat    # Rp0, no AI
    .venv/bin/python -m scripts.spreadsheet_accuracy percobaan   # 3 files
    .venv/bin/python -m scripts.spreadsheet_accuracy lengkap     # 27 files
    .venv/bin/python -m scripts.spreadsheet_accuracy lengkap --berkas NAME…
    .venv/bin/python -m scripts.spreadsheet_accuracy asli PATH…  # real files
    .venv/bin/python -m scripts.spreadsheet_accuracy lengkap --tersimpan  # Rp0
    .venv/bin/python -m scripts.spreadsheet_accuracy tulis       # write the set

Everything it keeps (the Gemini key, the AI replies, the ledger, the results)
lives in the accuracy folder, `~/prism-uji-akurasi` unless `--folder` or
PRISM_ACCURACY_DIR says otherwise; it must lie outside every repository. The
key comes from PRISM_GEMINI_API_KEY in the environment, the folder's `.env`
(written by `scripts/uji_akurasi_spreadsheet.sh`) or the backend `.env`, and
is never shown. `--tersimpan` reads only the files with a kept reply and sends
nothing.
"""

import argparse
import asyncio
import json
import os
import sys
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dotenv import dotenv_values

from app.core.config import BACKEND_ROOT, Settings
from app.modules.extraction.printed import printed_decimal
from app.modules.extraction.selection import select_spreadsheet_client
from app.modules.extraction.structured import (
    StructuredReply,
    StructuredRequest,
    Usage,
)

from . import cases
from .cost import Price, answer_tokens, estimate_tokens
from .keyed import answer_to
from .run import (
    DEFAULT_BUDGET,
    DEFAULT_KURS,
    Options,
    Refused,
    outside_repositories,
    results_folder,
    run_real,
    run_synthetic,
)

DEFAULT_FOLDER = Path("~/prism-uji-akurasi")


class KeyAnswers:
    """Answers every synthetic workbook with its own key, for `uji-alat`. Its
    tokens are counted as Gemini would bill them, never paid."""

    name = "kunci-jawaban"
    model = "kunci-jawaban"

    def __init__(self, by_name: dict[str, cases.Case]):
        self.by_name = by_name

    async def generate(self, request: StructuredRequest) -> StructuredReply:
        case = self.by_name[json.loads(request.content)["file"]]
        data = answer_to(case, request)
        tokens_in, _ = estimate_tokens(request)
        usage = Usage(self.model, tokens_in, answer_tokens(data), 0)
        return StructuredReply(data=data, usage=usage)


def _rupiah(text: str) -> Decimal:
    """A Rupiah amount: `10.000`, `10000` or `16.500,5`, read as printed
    Form A5 figures are."""
    value = printed_decimal(text.strip())
    if value is None:
        raise argparse.ArgumentTypeError(f"bukan angka: {text}")
    return Decimal(value)


def _usd(text: str) -> Decimal:
    """A US$ price per million tokens: `0.075`, `0,075` or `3.75`; the mark is
    always the decimal point, never thousands."""
    try:
        value = Decimal(text.strip().replace(",", "."))
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError(f"bukan angka: {text}") from exc
    if not value.is_finite() or value < 0:
        raise argparse.ArgumentTypeError(f"bukan harga: {text}")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.spreadsheet_accuracy",
        description="Uji akurasi pembaca spreadsheet OE dan Rincian Penawaran.",
    )
    parser.add_argument(
        "mode", choices=("uji-alat", "percobaan", "lengkap", "asli", "tulis")
    )
    parser.add_argument("paths", nargs="*", type=Path, help="berkas atau folder (asli)")
    parser.add_argument("--folder", type=Path, help="folder uji akurasi, di luar repo")
    parser.add_argument("--model", help="model Gemini; bawaan PRISM_SPREADSHEET_MODEL")
    parser.add_argument("--anggaran", type=_rupiah, help="batas total biaya, Rupiah")
    parser.add_argument("--kurs", type=_rupiah, help="Rupiah per US$")
    parser.add_argument("--harga-masuk", type=_usd, help="US$ per 1 juta token masuk")
    parser.add_argument(
        "--harga-keluar", type=_usd, help="US$ per 1 juta token keluar dan berpikir"
    )
    parser.add_argument(
        "--berkas",
        nargs="+",
        metavar="NAMA",
        help="berkas sintetis yang dibaca saja, misalnya oe-12-panjang.xlsx",
    )
    parser.add_argument(
        "--tersimpan",
        action="store_true",
        help="baca ulang dari jawaban tersimpan saja: tidak ada yang dikirim, Rp0",
    )
    return parser


def _workbooks(paths: list[Path]) -> list[Path]:
    found = []
    for path in paths:
        path = path.expanduser()
        if path.is_dir():
            found += sorted(
                p
                for p in path.iterdir()
                if p.suffix.lower() == ".xlsx" and not p.name.startswith("~$")
            )
        elif path.is_file():
            found.append(path)
        else:
            raise Refused(f"Tidak ditemukan: {path}")
    if not found:
        raise Refused("Tidak ada berkas .xlsx yang diberikan.")
    return found


def _confirm(question: str) -> bool:
    try:
        return input(f"? {question} [y/N] ").strip().lower().startswith("y")
    except EOFError:
        return False


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    folder = outside_repositories(
        arguments.folder or Path(os.environ.get("PRISM_ACCURACY_DIR") or DEFAULT_FOLDER)
    )
    local = {k: v for k, v in dotenv_values(folder / ".env").items() if v is not None}

    def setting(name: str, given: Decimal | None, default: Decimal) -> Decimal:
        if given is not None:
            return given
        text = os.environ.get(name) or local.get(name)
        return _rupiah(text) if text else default

    if arguments.mode == "tulis":
        out = folder / "sintetis"
        out.mkdir(parents=True, exist_ok=True)
        for case in cases.all_cases():
            (out / case.name).write_bytes(case.content)
            print(f"{case.name:36} {case.about}")
        print(f"\nDitulis ke {out}")
        return 0

    say = print
    if arguments.mode == "uji-alat":
        by_name = {case.name: case for case in cases.all_cases()}
        with tempfile.TemporaryDirectory() as scratch:
            options = Options(
                folder=Path(scratch),
                model=KeyAnswers.model,
                thinking_level="",
                price=Price(Decimal(0), Decimal(0)),
            )
            report = asyncio.run(
                run_synthetic(
                    by_name.values(),
                    KeyAnswers(by_name),
                    options,
                    mode="uji-alat",
                    confirm=lambda question: True,
                    say=say,
                )
            )
        right = report is not None and report.count("BENAR") == len(report.files)
        print("\nAlat bekerja: semua kunci jawaban terbaca benar." if right else "")
        return 0 if right else 1

    settings = Settings(  # pyright: ignore[reportCallIssue]
        _env_file=(BACKEND_ROOT / ".env", folder / ".env")
    )
    model = arguments.model or settings.spreadsheet_model
    price = None
    if arguments.harga_masuk is not None or arguments.harga_keluar is not None:
        if arguments.harga_masuk is None or arguments.harga_keluar is None:
            raise Refused("Isi --harga-masuk dan --harga-keluar bersama.")
        price = Price(arguments.harga_masuk, arguments.harga_keluar)
    options = Options(
        folder=folder,
        model=model,
        thinking_level=settings.spreadsheet_thinking_level,
        budget=setting("PRISM_ACCURACY_BUDGET", arguments.anggaran, DEFAULT_BUDGET),
        kurs=setting("PRISM_ACCURACY_KURS", arguments.kurs, DEFAULT_KURS),
        price=price,
        key_ready=bool(settings.gemini_api_key.get_secret_value()),
        max_bytes=settings.max_upload_bytes,
        kept_only=arguments.tersimpan,
        part_rows=settings.spreadsheet_part_rows,
        deadline_seconds=settings.spreadsheet_deadline_seconds,
    )
    # One attempt per request: a retry inside the client would be paid for
    # without the ledger seeing it. A failed file is read again on the next run.
    client = select_spreadsheet_client(
        settings.model_copy(
            update={"spreadsheet_model": model, "gemini_max_attempts": 1}
        )
    )
    if arguments.mode == "asli":
        report = asyncio.run(
            run_real(
                _workbooks(arguments.paths), client, options, confirm=_confirm, say=say
            )
        )
    else:
        wanted = set(arguments.berkas or ())
        unknown = sorted(wanted - {case.name for case in cases.all_cases()})
        if unknown:
            raise Refused(f"Tidak ada berkas sintetis bernama {', '.join(unknown)}.")
        picked = [
            case
            for case in cases.all_cases()
            if (case.name in wanted)
            or (
                not wanted and (arguments.mode == "lengkap" or case.name in cases.PILOT)
            )
        ]
        report = asyncio.run(
            run_synthetic(
                picked, client, options, mode=arguments.mode, confirm=_confirm, say=say
            )
        )
    if report is not None:
        print(f"\nHasil disimpan di {results_folder(folder)}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Refused as refused:
        print(refused, file=sys.stderr)
        sys.exit(2)
