"""One accuracy run: estimate, confirm, read every file through the real
spreadsheet reader, compare, report and keep the results.

Before anything is sent the run works out each file's requests through the
reader itself (a long sheet goes in parts), shows what they are estimated to
cost and what repair rounds may add at most, and asks. It then reads file by
file through a `MeteredClient`: a kept reply costs nothing, a new one is sent
only while the ledger stays within the budget, and the run stops there. A
model dearer than the default reads only the files the default model got
wrong.

Real files are reported without their content: no file name, sheet name,
text or figure, only counts, codes, tokens, cost and time. Everything is kept
in the accuracy folder, which must lie outside every repository.
"""

import hashlib
import json
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.core.config import GEMINI_DEFAULT_MODEL
from app.modules.documents.contracts import DocumentError, DocumentRole
from app.modules.extraction.contracts import ExtractionFailed
from app.modules.extraction.spreadsheet import SpreadsheetNotRead, SpreadsheetReader
from app.modules.extraction.spreadsheet.parts import PART_ROWS
from app.modules.extraction.spreadsheet.request import asked
from app.modules.extraction.structured import (
    StructuredClient,
    StructuredReply,
    StructuredRequest,
)

from .book import Case
from .compare import (
    LABEL_FIELD,
    Comparison,
    compare,
    labels_available,
    unpaired_items,
)
from .cost import (
    Ledger,
    Price,
    estimate_tokens,
    known_price,
    shown_count,
    shown_rupiah,
)
from .replies import NOT_KEPT, MeteredClient, Replies

DEFAULT_BUDGET = Decimal(10_000)
# Rupiah per US$; set with --kurs. Kept on the high side, so the budget stops
# early rather than late.
DEFAULT_KURS = Decimal(16_500)
MAX_BYTES = 10 * 1024 * 1024

# Verdicts. A synthetic file is RIGHT or WRONG against its key; a real file,
# without a key, is READ. FAILED: no table came back.
RIGHT = "BENAR"
WRONG = "SALAH"
READ = "TERBACA"
FAILED = "GAGAL"
NOT_RUN = "TIDAK DIJALANKAN"


class Refused(Exception):
    """The run cannot start; the message says why, in plain words."""


def outside_repositories(folder: Path) -> Path:
    """`folder`, resolved, when no folder above it is a Git work tree."""
    folder = folder.expanduser().resolve()
    for place in (folder, *folder.parents):
        if (place / ".git").exists():
            raise Refused(
                f"Folder {folder} ada di dalam repo ({place}); "
                "pilih folder di luar repo."
            )
    return folder


@dataclass
class Options:
    folder: Path
    model: str
    thinking_level: str
    budget: Decimal = DEFAULT_BUDGET
    kurs: Decimal = DEFAULT_KURS
    # Given by hand; otherwise the known price of the model.
    price: Price | None = None
    default_model: str = GEMINI_DEFAULT_MODEL
    # A Gemini key is there to send with.
    key_ready: bool = True
    today: date = field(default_factory=date.today)
    max_bytes: int = MAX_BYTES
    # Read only the files with a kept reply, the rest left out, and send
    # nothing, whatever the client given.
    kept_only: bool = False
    # Rows of one sheet in one request, and the limit of a whole reading, as
    # the server reads (PRISM_SPREADSHEET_PART_ROWS, _DEADLINE_SECONDS).
    part_rows: int = PART_ROWS
    deadline_seconds: float | None = None

    def price_of(self, model: str) -> Price | None:
        if model == self.model and self.price is not None:
            return self.price
        return known_price(model, self.today)


@dataclass
class Entry:
    name: str
    filename: str
    content: bytes
    role: str | None
    case: Case | None = None


@dataclass
class FileResult:
    name: str
    verdict: str
    code: str | None = None
    # Why a file was not read: the AI's failure or the check its answer
    # failed, as the server logs it; never content.
    reason: str | None = None
    comparison: Comparison | None = None
    # Real files: what was read, as counts.
    document_kind: str | None = None
    tables: int = 0
    kinds: dict[str, int] = field(default_factory=dict)
    figures_read: int = 0
    figures_unreadable: int = 0
    labelled_rows: int | None = None
    sheet_warnings: int | None = None
    # The rows of the tables read.
    rows: int = 0
    calls: int = 0
    kept: bool = False
    input_tokens: int | None = None
    output_tokens: int | None = None
    thinking_tokens: int | None = None
    rupiah: Decimal = Decimal(0)
    paid: Decimal = Decimal(0)
    seconds: float = 0.0
    expects_labels: bool = False

    @property
    def problems(self) -> list[str]:
        return self.comparison.problems if self.comparison else []

    @property
    def missed_label(self) -> bool:
        """Wrong, or holding an error of its own, yet without the label."""
        c = self.comparison
        if c is None or c.labels is None:
            return False
        return (not c.right and not c.labels.labelled) or bool(c.labels.missed)

    @property
    def false_label(self) -> bool:
        c = self.comparison
        if c is None or c.labels is None or self.verdict != RIGHT:
            return False
        return c.labels.labelled and not self.expects_labels


@dataclass
class Report:
    mode: str
    model: str
    thinking_level: str
    price: Price | None
    kurs: Decimal
    budget: Decimal
    spent_before: Decimal
    spent_after: Decimal
    files: list[FileResult]
    labels: bool
    stopped: str | None = None
    at: str = field(
        default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds")
    )

    @property
    def swapped_files(self) -> int:
        return sum(1 for f in self.files if f.comparison and f.comparison.swapped_rows)

    @property
    def swapped_rows(self) -> int:
        return sum(f.comparison.swapped_rows for f in self.files if f.comparison)

    def count(self, verdict: str) -> int:
        return sum(1 for f in self.files if f.verdict == verdict)

    def lines(self) -> list[str]:
        return _lines(self)

    def to_json(self) -> dict[str, Any]:
        def plain(value: Any) -> Any:
            if isinstance(value, Decimal):
                return format(value, "f")
            if isinstance(value, dict):
                return {k: plain(v) for k, v in value.items()}
            if isinstance(value, list | tuple):
                return [plain(v) for v in value]
            return value

        return {k: plain(v) for k, v in asdict(self).items()}


# --- working out the requests without sending them ---------------------------------


class _Offline:
    """The client of a run that reads kept replies only: it never sends, and
    keeps what it was asked."""

    name = "jawaban-tersimpan"

    def __init__(self, model: str):
        self.model = model
        self.requests: list[StructuredRequest] = []

    async def generate(self, request: StructuredRequest) -> StructuredReply:
        self.requests.append(request)
        raise ExtractionFailed(NOT_KEPT)


async def _unkept(
    entry: Entry, options: Options, metered: MeteredClient
) -> list[StructuredRequest] | None:
    """The requests a reading of the file would send for want of a kept
    reply; None when the file cannot be opened. Without a kept first reply,
    every request of the reading, as if every long sheet held a table; with
    one, the parts and the repair it leads to that have none."""
    offline = _Offline(options.model)
    kept_only = MeteredClient(
        offline,
        metered.replies,
        metered.ledger,
        thinking_level=options.thinking_level,
        price=metered.price,
        kurs=options.kurs,
        budget=Decimal("Infinity"),
    )
    reader = SpreadsheetReader(
        kept_only,
        external_allowed=True,
        max_bytes=options.max_bytes,
        part_rows=options.part_rows,
    )
    try:
        await reader.read(entry.content, entry.filename, _role(entry.role))
    except SpreadsheetNotRead:
        pass
    except DocumentError:
        return None
    if offline.requests and asked(offline.requests[0].content).first:
        return await reader.requests(entry.content, entry.filename)
    # A part sent once more is not estimated twice.
    by_key = {metered.key(request): request for request in offline.requests}
    return list(by_key.values())


async def _possible_repairs(
    entry: Entry, options: Options, requests: list[StructuredRequest]
) -> list[StructuredRequest]:
    """What repair rounds may add to `requests`, the requests of a reading
    not kept yet: after a kept reply that leads to a repair, one more round
    like it; otherwise about the most a reading's rounds send
    (`possible_repairs`)."""
    repairs = [request for request in requests if asked(request.content).repair]
    if not repairs:
        reader = SpreadsheetReader(
            _Offline(options.model),
            external_allowed=True,
            max_bytes=options.max_bytes,
            part_rows=options.part_rows,
        )
        return await reader.possible_repairs(entry.content, entry.filename)
    return repairs


def _role(role: str | None) -> DocumentRole | None:
    return DocumentRole(role) if role else None


# --- earlier results ------------------------------------------------------------------


def results_folder(folder: Path) -> Path:
    return folder / "hasil"


def failed_before(folder: Path, model: str) -> set[str]:
    """Files whose latest reading with `model` was not right."""
    latest: dict[str, tuple[str, bool]] = {}
    for path in sorted(results_folder(folder).glob("*.json")):
        report = json.loads(path.read_text())
        if report["model"] != model:
            continue
        for result in report["files"]:
            if result["verdict"] == NOT_RUN:
                continue
            failed = result["verdict"] in (WRONG, FAILED) or bool(
                result.get("labelled_rows") or result.get("sheet_warnings")
            )
            latest[result["name"]] = (report["at"], failed)
    return {name for name, (_, failed) in latest.items() if failed}


# --- the run --------------------------------------------------------------------------


async def _run(
    entries: list[Entry],
    inner: StructuredClient,
    options: Options,
    *,
    mode: str,
    confirm: Callable[[str], bool],
    say: Callable[[str], None],
) -> Report | None:
    folder = outside_repositories(options.folder)
    price = options.price_of(options.model)
    default_price = options.price_of(options.default_model)
    if price is None:
        raise Refused(
            f"Harga model {options.model} belum diketahui; isi --harga-masuk dan "
            "--harga-keluar (US$ per 1 juta token). Tidak ada yang dikirim."
        )
    # A default price that is no longer known counts the other model as dearer.
    if options.model != options.default_model and (
        default_price is None
        or price.input > default_price.input
        or price.output > default_price.output
    ):
        failed = failed_before(folder, options.default_model)
        entries = [e for e in entries if e.name in failed]
        if not entries:
            raise Refused(
                f"Model {options.model} lebih mahal dari {options.default_model} "
                "dan hanya dipakai untuk berkas yang gagal dengan "
                f"{options.default_model}. Belum ada berkas yang gagal."
            )
        say(
            f"Model {options.model} lebih mahal: hanya {len(entries)} berkas yang "
            f"gagal dengan {options.default_model} yang dibaca."
        )
    replies = Replies(folder / "jawaban-ai")
    ledger = Ledger(folder / "pengeluaran.json")
    if options.kept_only:
        inner = _Offline(options.model)
    metered = MeteredClient(
        inner,
        replies,
        ledger,
        thinking_level=options.thinking_level,
        price=price,
        kurs=options.kurs,
        budget=options.budget,
    )

    estimate = Decimal(0)
    # What repair rounds may add, when checks of a reading fail.
    repairs = Decimal(0)
    fresh = 0
    sent = 0
    rows = []
    not_kept: set[str] = set()
    # What each file not kept yet is estimated to cost, all its requests.
    costs: dict[str, Decimal] = {}
    for entry in entries:
        requests = await _unkept(entry, options, metered)
        if requests is None:
            rows.append(f"  {entry.name:38} tidak bisa dibuka, Rp0")
            continue
        if not requests:
            rows.append(f"  {entry.name:38} jawaban tersimpan, Rp0")
            continue
        if options.kept_only:
            not_kept.add(entry.name)
            rows.append(f"  {entry.name:38} belum tersimpan, dilewati")
            continue
        fresh += 1
        sent += len(requests)
        tokens = [estimate_tokens(request) for request in requests]
        cost = sum((metered.estimate(request) for request in requests), Decimal(0))
        costs[entry.name] = cost
        estimate += cost
        line = (
            f"  {entry.name:38} ~{shown_count(sum(t[0] for t in tokens))} masuk, "
            f"~{shown_count(sum(t[1] for t in tokens))} keluar+berpikir, "
            f"{shown_rupiah(cost)}"
        )
        if len(requests) > 1:
            line += f", {len(requests)} permintaan"
        possible = await _possible_repairs(entry, options, requests)
        extra = sum((metered.estimate(request) for request in possible), Decimal(0))
        if extra:
            line += f", perbaikan sampai {shown_rupiah(extra)}"
        repairs += extra
        rows.append(line)
    say(
        f"Perkiraan biaya ({mode}, model {options.model}, berpikir "
        f"{options.thinking_level or 'bawaan'}, kurs {shown_rupiah(options.kurs)}/US$):"
    )
    for line in rows:
        say(line)
    if fresh:
        if not options.key_ready:
            raise Refused("Kunci Gemini belum diisi. Tidak ada yang dikirim.")
        remaining = options.budget - ledger.spent
        say(
            f"Total perkiraan {shown_rupiah(estimate)} untuk {fresh} bacaan baru "
            f"({sent} permintaan, tanpa coba ulang)."
        )
        if repairs:
            say(
                "Putaran perbaikan, bila ada pemeriksaan yang gagal: paling "
                f"banyak {shown_rupiah(repairs)} lagi."
            )
        say(
            f"Terpakai sejauh ini {shown_rupiah(ledger.spent)} dari batas "
            f"{shown_rupiah(options.budget)}; sisa {shown_rupiah(remaining)}."
        )
        if estimate + repairs > remaining:
            say("Perkiraan melewati sisa batas: uji berhenti sendiri di batas.")
        if not confirm("Kirim ke Gemini dan lanjut?"):
            say("Dibatalkan. Tidak ada yang dikirim.")
            return None
    elif not_kept:
        say("Hanya jawaban tersimpan yang dibaca: tidak ada yang dikirim.")
    else:
        say("Semua jawaban sudah tersimpan: tidak ada biaya.")

    spent_before = ledger.spent
    reader = SpreadsheetReader(
        metered,
        external_allowed=True,
        max_bytes=options.max_bytes,
        part_rows=options.part_rows,
        deadline_seconds=options.deadline_seconds,
    )
    results = []
    readings = {}
    for entry in entries:
        if entry.name in not_kept:
            results.append(FileResult(entry.name, NOT_RUN, code=NOT_KEPT))
            continue
        # A reading the rest of the budget cannot finish is not started: its
        # parts would be paid for and the file still not read.
        if not metered.admit(costs.get(entry.name, Decimal(0))):
            results.append(FileResult(entry.name, NOT_RUN, code=metered.stopped))
            continue
        say(f"  membaca {entry.name} …")
        metered.new_reading()
        started = time.monotonic()
        reading, failure = None, None
        try:
            reading = await reader.read(
                entry.content, entry.filename, _role(entry.role)
            )
        except DocumentError as error:
            failure = error
        wall = time.monotonic() - started
        if metered.stopped == "BUDGET" and not any(not c.kept for c in metered.calls):
            results.append(FileResult(entry.name, NOT_RUN, code="BUDGET"))
            continue
        results.append(_result(entry, reading, failure, metered, wall))
        if reading is not None:
            readings[entry.name] = reading
    _check_pairs(entries, readings, results)
    report = Report(
        mode=mode,
        model=options.model,
        thinking_level=options.thinking_level,
        price=price,
        kurs=options.kurs,
        budget=options.budget,
        spent_before=spent_before,
        spent_after=ledger.spent,
        files=results,
        labels=labels_available(),
        stopped=metered.stopped,
    )
    _keep(folder, report)
    for line in report.lines():
        say(line)
    return report


def _result(
    entry, reading, failure: DocumentError | None, metered: MeteredClient, wall: float
) -> FileResult:
    calls = metered.calls
    usages = [c.usage for c in calls if c.usage is not None]

    def total(attribute: str) -> int | None:
        values = [getattr(u, attribute) for u in usages]
        return sum(values) if values and all(v is not None for v in values) else None

    result = FileResult(
        entry.name,
        FAILED if reading is None else READ,
        code=failure.code if failure else None,
        reason=failure.reason if isinstance(failure, SpreadsheetNotRead) else None,
        calls=len(calls),
        kept=bool(calls) and all(c.kept for c in calls),
        input_tokens=total("input_tokens"),
        output_tokens=total("output_tokens"),
        thinking_tokens=total("thinking_tokens"),
        rupiah=sum((c.rupiah for c in calls), Decimal(0)),
        paid=sum((c.paid for c in calls), Decimal(0)),
        # A kept reply is instant; its first reading's time counts.
        seconds=round(wall + sum(c.seconds for c in calls if c.kept), 2),
        expects_labels=bool(entry.case and entry.case.labels),
    )
    if reading is not None:
        result.rows = sum(len(sheet["rows"]) for sheet in reading.sheets)
    if entry.case is not None:
        if reading is None:
            return result
        comparison = compare(
            entry.case, reading.document_kind, reading.sheet_id, reading.sheets
        )
        result.comparison = comparison
        result.verdict = RIGHT if comparison.right else WRONG
        return result
    if reading is not None:
        rows = [row for sheet in reading.sheets for row in sheet["rows"]]
        result.document_kind = reading.document_kind
        result.tables = len(reading.sheets)
        result.kinds = dict(Counter(row["kind"] for row in rows))
        amounts = [
            amount
            for row in rows
            for amount in (
                row.get("material"),
                row.get("services"),
                row.get("combined"),
            )
            if amount
        ]
        result.figures_read = sum(1 for a in amounts if a["state"] == "VALUE")
        result.figures_unreadable = sum(
            1 for a in amounts if a["state"] == "UNAVAILABLE"
        )
        if labels_available():
            result.labelled_rows = sum(1 for row in rows if row.get(LABEL_FIELD))
            result.sheet_warnings = sum(
                len(sheet.get("warnings", [])) for sheet in reading.sheets
            )
    return result


def _check_pairs(
    entries: list[Entry], readings: dict[str, Any], results: list[FileResult]
) -> None:
    """Both files of a pair read: an Item of either that Harga Timpang cannot
    pair makes both wrong."""
    by_name = {result.name: result for result in results}
    for entry in entries:
        case = entry.case
        if case is None or case.pair is None or case.document_kind != "OE":
            continue
        if entry.name not in readings or case.pair not in readings:
            continue
        missing = unpaired_items(readings[entry.name], readings[case.pair])
        if not missing:
            continue
        for name, other in ((entry.name, case.pair), (case.pair, entry.name)):
            result = by_name[name]
            if result.comparison is None:
                continue
            result.comparison.unpaired = len(missing)
            result.comparison.problems.append(
                f"{len(missing)} Item tidak terpasang dengan {other}: "
                + "; ".join(missing[:3])
            )
            result.verdict = WRONG


def _keep(folder: Path, report: Report) -> None:
    out = results_folder(folder)
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
    base = out / f"{stamp}-{report.mode}"
    base.with_suffix(".json").write_text(json.dumps(report.to_json(), indent=1))
    base.with_suffix(".txt").write_text("\n".join(report.lines()) + "\n")


# --- the report -----------------------------------------------------------------------


def _tokens(value: int | None) -> str:
    return "-" if value is None else shown_count(value)


def _lines(report: Report) -> list[str]:
    lines = ["", f"Hasil ({report.mode}, model {report.model}):"]
    synthetic = report.mode != "asli"
    for f in report.files:
        cost = f"{_tokens(f.input_tokens)} masuk, {_tokens(f.output_tokens)} keluar, "
        cost += f"{_tokens(f.thinking_tokens)} berpikir, {shown_rupiah(f.rupiah)}, "
        cost += f"{f.seconds:.1f} detik".replace(".", ",")
        if f.kept:
            cost += " (tersimpan)"
        head = f"- {f.name}: {f.verdict}"
        if f.code == "BUDGET":
            head += " (batas biaya)"
        elif f.code == NOT_KEPT:
            head += " (belum tersimpan)"
        elif f.code:
            head += f" {f.code}"
        if f.reason:
            head += f" ({f.reason})"
        c = f.comparison
        if c is not None:
            head += (
                f"; struktur {c.rows_right}/{c.rows}"
                f", angka {c.figures_right}/{c.figures}"
                f", jenis {'ya' if c.kind_right else 'tidak'}"
                f", sheet {'ya' if c.sheets_right else 'tidak'}"
            )
            if c.swapped_rows:
                head += f", Material/Jasa tertukar {c.swapped_rows} baris"
            if c.labels is not None:
                head += f", label {'ada' if c.labels.labelled else 'tidak ada'}"
                if c.labels.missed:
                    head += f" (terlewat: {', '.join(c.labels.missed)})"
                if c.labels.unexpected:
                    head += f", baris berlabel tanpa sebab {c.labels.unexpected}"
        elif f.verdict == READ:
            kinds = ", ".join(f"{k} {n}" for k, n in sorted(f.kinds.items()))
            head += (
                f"; jenis {f.document_kind}, {f.tables} tabel, baris: {kinds}; angka "
                f"terbaca {f.figures_read}, tidak terbaca {f.figures_unreadable}"
            )
            if f.labelled_rows is not None:
                head += (
                    f"; baris berlabel {f.labelled_rows}"
                    f", peringatan sheet {f.sheet_warnings}"
                )
        if f.verdict != NOT_RUN:
            head += f"; {cost}"
        lines.append(head)
        for problem in f.problems[:12]:
            lines.append(f"    {problem}")
        if len(f.problems) > 12:
            lines.append(f"    … {len(f.problems) - 12} lagi")
    ran = [f for f in report.files if f.verdict != NOT_RUN]
    lines.append("")
    lines.append("Ringkasan:")
    if synthetic:
        compared = [f.comparison for f in report.files if f.comparison is not None]
        lines.append(
            f"- Benar {report.count('BENAR')} dari {len(report.files)} berkas; salah "
            f"{report.count('SALAH')}; gagal baca {report.count('GAGAL')}; tidak "
            f"dijalankan {report.count(NOT_RUN)}"
        )
        lines.append(
            f"- Struktur benar {sum(c.rows_right for c in compared)} dari "
            f"{sum(c.rows for c in compared)} baris; angka benar "
            f"{sum(c.figures_right for c in compared)} dari "
            f"{sum(c.figures for c in compared)}"
        )
        lines.append(
            f"- Material dan Jasa tertukar: {report.swapped_files} berkas "
            f"({report.swapped_rows} baris)"
        )
        if report.labels:
            lines.append(
                "- Berkas salah yang lolos tanpa label: "
                f"{sum(1 for f in report.files if f.missed_label)}"
            )
            lines.append(
                "- Berkas benar yang tetap diberi label: "
                f"{sum(1 for f in report.files if f.false_label)}"
            )
        else:
            lines.append("- Berkas salah yang lolos tanpa label: belum tersedia")
            lines.append("- Berkas benar yang tetap diberi label: belum tersedia")
    else:
        lines.append(
            f"- Terbaca {report.count('TERBACA')} dari {len(report.files)} berkas; "
            f"gagal baca {report.count('GAGAL')}; tidak dijalankan "
            f"{report.count(NOT_RUN)}"
        )

    def summed(attribute: str) -> int:
        return sum(getattr(f, attribute) or 0 for f in ran)

    lines.append(
        f"- Token: masuk {shown_count(summed('input_tokens'))}, keluar "
        f"{shown_count(summed('output_tokens'))}, berpikir "
        f"{shown_count(summed('thinking_tokens'))}"
    )
    counted = [f for f in ran if f.rows and f.output_tokens is not None]
    if counted:
        rows = sum(f.rows for f in counted)
        per_row = sum(f.output_tokens or 0 for f in counted) / rows
        # The key's own answers are counted, not paid for.
        guessed = " (perkiraan)" if report.mode == "uji-alat" else ""
        lines.append(
            f"- Token keluar per baris{guessed}: {per_row:.1f}".replace(".", ",")
            + f" ({shown_count(rows)} baris)"
        )
    paid = sum((f.paid for f in ran), Decimal(0))
    worth = sum((f.rupiah for f in ran), Decimal(0))
    lines.append(
        f"- Biaya bacaan ini {shown_rupiah(worth)}: dibayar sekarang "
        f"{shown_rupiah(paid)}, dari jawaban tersimpan {shown_rupiah(worth - paid)}"
    )
    if ran:
        seconds = [f.seconds for f in ran]
        average = sum(seconds) / len(seconds)
        lines.append(
            f"- Waktu per berkas: rata-rata {average:.1f} detik, terlama "
            f"{max(seconds):.1f} detik".replace(".", ",")
        )
    lines.append(
        f"- Pengeluaran uji akurasi sejauh ini {shown_rupiah(report.spent_after)} dari "
        f"batas {shown_rupiah(report.budget)}"
    )
    if report.stopped == "BUDGET":
        lines.append("- Berhenti: batas biaya tercapai.")
    elif report.stopped:
        lines.append(f"- Berhenti: Gemini menolak permintaan ({report.stopped}).")
    return lines


# --- entry points ---------------------------------------------------------------------


async def run_synthetic(
    cases: Iterable[Case],
    inner: StructuredClient,
    options: Options,
    *,
    mode: str = "sintetis",
    confirm: Callable[[str], bool],
    say: Callable[[str], None],
) -> Report | None:
    entries = [Entry(c.name, c.name, c.content, c.role, case=c) for c in cases]
    return await _run(entries, inner, options, mode=mode, confirm=confirm, say=say)


def real_entries(paths: Iterable[Path]) -> list[Entry]:
    """Real workbooks, named by their content's SHA-256, never by their name."""
    entries = []
    for path in paths:
        content = path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()[:12]
        entries.append(Entry(f"asli-{digest}", path.name, content, None))
    return entries


async def run_real(
    paths: Iterable[Path],
    inner: StructuredClient,
    options: Options,
    *,
    confirm: Callable[[str], bool],
    say: Callable[[str], None],
) -> Report | None:
    entries = real_entries(paths)
    return await _run(entries, inner, options, mode="asli", confirm=confirm, say=say)
