"""The spreadsheet accuracy tool, run with a fake AI and stored replies.

The tool sends synthetic (and, on Hery's laptop, real) workbooks through the
real spreadsheet reader and compares each reading with the answer key. Here
the AI is a fake that answers what each test decides, so nothing reaches
Gemini and nothing is paid. Every folder the tool writes is a temporary one.
"""

import asyncio
import copy
import json
from datetime import date
from decimal import Decimal

import pytest

from app.modules.extraction.contracts import ExtractionFailed
from app.modules.extraction.spreadsheet import SpreadsheetReader
from app.modules.extraction.spreadsheet.request import READER_VERSION
from app.modules.extraction.structured import StructuredReply, Usage
from scripts.spreadsheet_accuracy import cases as synthetic
from scripts.spreadsheet_accuracy import replies as kept_replies
from scripts.spreadsheet_accuracy.compare import compare
from scripts.spreadsheet_accuracy.cost import Price, estimate_tokens, rupiah, usd
from scripts.spreadsheet_accuracy.keyed import answer_of, answer_to
from scripts.spreadsheet_accuracy.run import Options, Refused, run_real, run_synthetic


class FakeAI:
    """Answers each workbook through `answer`, a function of the case, and
    keeps the requests."""

    name = "fake"
    model = "gemini-3.8-flash"

    def __init__(self, answer, usage=(1000, 200, 300)):
        self.answer = answer
        self.usage = usage
        self.requests = []

    async def generate(self, request):
        self.requests.append(request)
        return StructuredReply(
            data=copy.deepcopy(self.answer(request)),
            usage=Usage(self.model, *self.usage),
        )


CASES = {case.name: case for case in synthetic.all_cases()}


def by_file(cases):
    """An AI stand-in that answers each request with that file's key."""

    def answer(request):
        return answer_to(cases[json.loads(request.content)["file"]], request)

    return answer


def options(tmp_path, **extra):
    settings = {"model": "gemini-3.8-flash", "thinking_level": "low"} | extra
    return Options(folder=tmp_path / "uji", **settings)


def run(tmp_path, ai, names=None, *, confirm=lambda text: True, **extra):
    picked = [CASES[n] for n in names] if names else list(CASES.values())
    lines: list[str] = []
    report = asyncio.run(
        run_synthetic(
            picked,
            ai,
            options(tmp_path, **extra),
            confirm=confirm,
            say=lines.append,
        )
    )
    return report, "\n".join(lines)


def test_every_synthetic_workbook_read_with_its_own_key_comes_out_right(tmp_path):
    ai = FakeAI(by_file(CASES))

    report, _ = run(tmp_path, ai)

    assert len(report.files) == 27
    wrong = {f.name: f.problems for f in report.files if f.verdict != "BENAR"}
    assert wrong == {}
    assert report.swapped_files == 0
    # Labelled where the file is wrong, and only there.
    assert [f.name for f in report.files if f.missed_label or f.false_label] == []


def swapped(answer):
    """The answer with the Material and Jasa columns read for each other."""
    other = {
        "UNIT_PRICE_MATERIAL": "UNIT_PRICE_SERVICES",
        "UNIT_PRICE_SERVICES": "UNIT_PRICE_MATERIAL",
        "AMOUNT_MATERIAL": "AMOUNT_SERVICES",
        "AMOUNT_SERVICES": "AMOUNT_MATERIAL",
    }
    for table in answer["tables"]:
        for column in table["columns"]:
            column["role"] = other.get(column["role"], column["role"])
    return answer


def test_material_and_jasa_read_for_each_other_are_counted_apart(tmp_path):
    name = "rp-06-material-jasa-mirip.xlsx"
    ai = FakeAI(lambda request: swapped(answer_of(CASES[name])))

    report, text = run(tmp_path, ai, [name])

    (result,) = report.files
    assert result.verdict == "SALAH"
    # Seven pump lines and "Rambu K3 dan barikade" carry both prices.
    assert result.comparison.swapped_rows == 8
    assert report.swapped_files == 1
    assert "Material dan Jasa tertukar: 1 berkas (8 baris)" in text


def test_a_misread_row_is_named_with_what_it_should_be(tmp_path):
    name = "oe-04-nomor-huruf.xlsx"
    answer = answer_of(CASES[name])
    table = answer["tables"][0]
    # The Keterangan line under "Kabel NYY 4 x 16 mm2" read as a new item.
    assert "\n13 D3\n" in table["rows"]
    table["rows"] = table["rows"].replace("\n13 D3\n", "\n13 I3\n")

    report, _ = run(tmp_path, FakeAI(lambda request: answer), [name])

    (result,) = report.files
    assert result.verdict == "SALAH"
    assert result.comparison.rows - result.comparison.rows_right == 1
    assert "RAB baris 13 ITEM di bawah 12, seharusnya DETAIL di bawah 12" in (
        result.problems
    )


def test_a_number_read_otherwise_than_written_is_a_wrong_row(tmp_path):
    name = synthetic.MOVING_VENDOR
    answer = answer_of(CASES[name])
    table = answer["tables"][0]
    # Column A, the number of Bab and their first level, left unread.
    table["columns"] = [c for c in table["columns"] if c["role"] != "NUMBER"]

    report, _ = run(tmp_path, FakeAI(lambda request: answer), [name])

    (result,) = report.files
    assert result.verdict == "SALAH"
    assert "BOQ baris 11 bernomor '', seharusnya '1.1'" in result.problems


def test_an_item_of_a_pair_that_does_not_pair_makes_both_files_wrong(tmp_path):
    oe, vendor = synthetic.MOVING_OE, synthetic.MOVING_VENDOR
    lost = answer_of(CASES[vendor])
    table = lost["tables"][0]
    table["columns"] = [c for c in table["columns"] if c["role"] != "NUMBER"]

    def answer(request):
        if json.loads(request.content)["file"] == vendor:
            return lost
        return answer_to(CASES[oe], request)

    report, _ = run(tmp_path, FakeAI(answer), [oe, vendor])

    verdicts = {f.name: f.verdict for f in report.files}
    assert verdicts == {oe: "SALAH", vendor: "SALAH"}
    (problem,) = [p for p in report.files[0].problems if "tidak terpasang" in p]
    # The three Items of Bab I, in each file.
    assert problem.startswith(f"6 Item tidak terpasang dengan {vendor}: ")
    # No label says so: a wrong file that passes unlabelled.
    assert sum(1 for f in report.files if f.missed_label) == 2


def test_a_kept_reply_is_used_again_without_asking_the_ai(tmp_path):
    names = ["oe-01-dasar.xlsx", "rp-04-harga-gabungan.xlsx"]
    first = FakeAI(by_file(CASES), usage=(4000, 1000, 600))
    run(tmp_path, first, names)
    assert len(first.requests) == 2
    again = FakeAI(by_file(CASES))
    asked = []

    report, text = run(tmp_path, again, names, confirm=asked.append)

    assert again.requests == []
    assert asked == []
    assert "Semua jawaban sudah tersimpan: tidak ada biaya." in text
    for result in report.files:
        assert result.verdict == "BENAR"
        assert result.kept
        assert result.paid == 0
        assert (result.input_tokens, result.output_tokens) == (4000, 1000)
        # 4.000 × US$0,75 + 1.600 × US$3,75 per juta = US$0,009 = Rp148,5.
        assert result.rupiah == Decimal("148.5")
    assert report.spent_after == report.spent_before == Decimal("297")


def test_a_long_workbook_is_estimated_and_read_in_parts(tmp_path):
    name = "oe-13-panjang-sekali.xlsx"
    ai = FakeAI(by_file(CASES))

    report, text = run(tmp_path, ai, [name])

    (result,) = report.files
    assert result.verdict == "BENAR"
    # BOQ OE holds 787 rows: the first request shows 197, three parts follow.
    assert len(ai.requests) == result.calls == 4
    (estimate,) = [line for line in text.splitlines() if line.startswith(f"  {name}")]
    assert ", 4 permintaan, perbaikan sampai Rp" in estimate
    assert (result.input_tokens, result.output_tokens) == (4000, 800)
    ledger = json.loads((tmp_path / "uji" / "pengeluaran.json").read_text())
    assert len(ledger["calls"]) == 4


def test_a_reply_kept_for_another_answer_format_is_not_used_again(
    tmp_path, monkeypatch
):
    names = ["oe-01-dasar.xlsx"]
    run(tmp_path, FakeAI(by_file(CASES)), names)
    monkeypatch.setattr(kept_replies, "READER_VERSION", READER_VERSION + 1)
    again = FakeAI(by_file(CASES))

    report, _ = run(tmp_path, again, names)

    assert len(again.requests) == 1
    assert not report.files[0].kept


def test_a_file_wrong_in_itself_is_repaired_once_from_the_key_and_kept_labelled(
    tmp_path,
):
    name = "oe-09-salah-hitung.xlsx"
    ai = FakeAI(by_file(CASES))

    report, text = run(tmp_path, ai, [name])

    (result,) = report.files
    assert result.verdict == "BENAR" and not result.missed_label
    # The key answers the rows that failed as before, so nothing gets better
    # and no second round follows.
    assert len(ai.requests) == result.calls == 2
    assert "repair" in json.loads(ai.requests[1].content)
    (estimate,) = [line for line in text.splitlines() if line.startswith(f"  {name}")]
    assert ", perbaikan sampai Rp" in estimate
    assert "Putaran perbaikan, bila ada pemeriksaan yang gagal: paling banyak Rp" in (
        text
    )
    again = FakeAI(lambda request: pytest.fail("asked"))

    report, text = run(tmp_path, again, [name])

    assert report.files[0].verdict == "BENAR" and report.files[0].kept
    assert "Semua jawaban sudah tersimpan: tidak ada biaya." in text


def test_a_repair_not_kept_is_estimated_with_one_more_round_and_asked_for(tmp_path):
    name = "oe-09-salah-hitung.xlsx"
    right = by_file(CASES)

    def repair_down(request):
        if "repair" in json.loads(request.content):
            raise ExtractionFailed("PROVIDER_UNAVAILABLE")
        return right(request)

    run(tmp_path, FakeAI(repair_down), [name])
    ai = FakeAI(right)
    asked = []

    report, text = run(tmp_path, ai, [name], confirm=lambda q: asked.append(q) or True)

    # The first reply is kept: only the repair goes, and maybe one more.
    assert asked == ["Kirim ke Gemini dan lanjut?"]
    (estimate,) = [line for line in text.splitlines() if line.startswith(f"  {name}")]
    assert "keluar+berpikir, Rp" in estimate and ", perbaikan sampai Rp" in estimate
    assert len(ai.requests) == 1 and "repair" in json.loads(ai.requests[0].content)
    assert report.files[0].verdict == "BENAR"


def estimates(name: str) -> list[Decimal]:
    """What each request of a reading of `name` is estimated to cost, with
    Gemini 3.8 Flash's price at Rp16.500 per US$."""
    planner = SpreadsheetReader(FakeAI(None), external_allowed=True, max_bytes=1 << 24)
    price = Price(Decimal("0.75"), Decimal("3.75"))
    return [
        rupiah(usd(price, *estimate_tokens(request)), Decimal(16_500))
        for request in asyncio.run(planner.requests(CASES[name].content, name))
    ]


def first_part(request) -> bool:
    """The request of oe-13's second part (rows from 201 on), the first sent
    after the first request."""
    sent = json.loads(request.content)
    return "part" in sent and sent["part"]["rows"][0]["row"] == 201


def test_a_part_sent_once_more_gets_a_reply_of_its_own_and_both_are_kept(tmp_path):
    name = "oe-13-panjang-sekali.xlsx"
    right = by_file(CASES)
    tries = []

    def once_broken(request):
        if first_part(request):
            tries.append(request)
            if len(tries) == 1:
                return {"rows": "201 Item"}
        return right(request)

    report, _ = run(tmp_path, FakeAI(once_broken), [name])
    assert report.files[0].verdict == "BENAR"
    assert len(tries) == 2
    again = FakeAI(lambda request: pytest.fail("asked"))

    report, _ = run(tmp_path, again, [name])

    # Read again from the kept replies, the broken one first.
    assert report.files[0].verdict == "BENAR" and report.files[0].kept


def test_a_part_not_kept_is_estimated_and_asked_for_before_it_is_sent(tmp_path):
    name = "oe-13-panjang-sekali.xlsx"
    right = by_file(CASES)

    def part_down(request):
        if first_part(request):
            raise ExtractionFailed("PROVIDER_UNAVAILABLE")
        return right(request)

    report, _ = run(tmp_path, FakeAI(part_down), [name])
    assert report.files[0].verdict == "GAGAL"
    ai = FakeAI(right)
    asked = []

    report, text = run(tmp_path, ai, [name], confirm=lambda q: asked.append(q) or True)

    # The first request and the other parts are kept: only that part goes.
    assert asked == ["Kirim ke Gemini dan lanjut?"]
    (estimate,) = [line for line in text.splitlines() if line.startswith(f"  {name}")]
    assert "keluar+berpikir, Rp" in estimate and "Rp0" not in estimate
    assert len(ai.requests) == 1 and first_part(ai.requests[0])
    assert report.files[0].verdict == "BENAR"


def test_a_reading_the_rest_of_the_budget_cannot_finish_is_not_started(tmp_path):
    name = "oe-13-panjang-sekali.xlsx"
    first, part, *_ = estimates(name)
    ai = FakeAI(by_file(CASES))

    # Room for the first request and one part, not for all four.
    report, text = run(tmp_path, ai, [name], budget=first + part * Decimal("1.5"))

    assert ai.requests == []
    assert report.files[0].verdict == "TIDAK DIJALANKAN"
    assert "Berhenti: batas biaya tercapai." in text


def test_kept_replies_are_read_again_past_the_budget(tmp_path):
    name = "oe-13-panjang-sekali.xlsx"
    run(tmp_path, FakeAI(by_file(CASES), usage=(20_000, 4_000, 0)), [name])
    again = FakeAI(lambda request: pytest.fail("asked"))

    # Spent more than this budget already: nothing new goes out, and the kept
    # replies cost nothing.
    report, _ = run(tmp_path, again, [name], budget=Decimal(1))

    assert report.files[0].verdict == "BENAR" and report.files[0].kept


def test_requests_in_flight_count_against_the_budget(tmp_path):
    class Slow(FakeAI):
        async def generate(self, request):
            # Both are in flight before either is paid for.
            await asyncio.sleep(0.05)
            return await super().generate(request)

    name = "oe-13-panjang-sekali.xlsx"
    _, part, *_ = estimates(name)
    inner = Slow(by_file(CASES), usage=(1, 1, 0))
    metered = kept_replies.MeteredClient(
        inner,
        kept_replies.Replies(tmp_path / "jawaban-ai"),
        kept_replies.Ledger(tmp_path / "pengeluaran.json"),
        thinking_level="low",
        price=Price(Decimal("0.75"), Decimal("3.75")),
        kurs=Decimal(16_500),
        budget=part * Decimal("1.5"),
    )
    planner = SpreadsheetReader(inner, external_allowed=True, max_bytes=1 << 24)
    _, one, *_ = asyncio.run(planner.requests(CASES[name].content, name))

    async def both():
        return await asyncio.gather(
            metered.generate(one), metered.generate(one), return_exceptions=True
        )

    sent, refused = asyncio.run(both())

    assert len(inner.requests) == 1
    assert isinstance(refused, kept_replies.BudgetReached)
    assert metered.stopped == "BUDGET"


def test_a_reply_that_cannot_be_used_is_kept_too(tmp_path):
    name = "oe-01-dasar.xlsx"

    class Truncated(FakeAI):
        async def generate(self, request):
            self.requests.append(request)
            raise ExtractionFailed("INVALID_EXTRACTION", Usage(self.model, 3000, 0, 0))

    first = Truncated(None)
    report, _ = run(tmp_path, first, [name])
    assert report.files[0].verdict == "GAGAL"
    assert report.files[0].code == "SPREADSHEET_NOT_READ"
    again = Truncated(None)

    report, _ = run(tmp_path, again, [name])

    assert again.requests == []
    assert report.files[0].verdict == "GAGAL"
    assert report.files[0].kept


def test_a_reply_the_reader_refuses_is_kept_and_reported_with_its_reason(tmp_path):
    name = "oe-01-dasar.xlsx"
    answer = answer_of(CASES[name])
    answer["tables"][0]["sheet"] = "Lampiran"
    refused = "INVALID_ANSWER reason=UNKNOWN_SHEET"
    first = FakeAI(lambda request: answer)
    report, text = run(tmp_path, first, [name])
    (result,) = report.files
    assert (result.verdict, result.code, result.reason) == (
        "GAGAL",
        "SPREADSHEET_NOT_READ",
        refused,
    )
    assert f"- {name}: GAGAL SPREADSHEET_NOT_READ ({refused});" in text
    assert report.to_json()["files"][0]["reason"] == refused
    again = FakeAI(lambda request: answer)

    report, _ = run(tmp_path, again, [name])

    assert again.requests == []
    (result,) = report.files
    assert (result.kept, result.paid, result.reason) == (True, 0, refused)


def test_the_estimate_is_shown_and_nothing_goes_out_without_a_yes(tmp_path):
    ai = FakeAI(by_file(CASES))
    asked = []

    def no(question):
        asked.append(question)
        return False

    report, text = run(tmp_path, ai, list(synthetic.PILOT), confirm=no)

    assert report is None
    assert ai.requests == []
    assert asked == ["Kirim ke Gemini dan lanjut?"]
    assert "Total perkiraan Rp" in text
    assert "untuk 3 bacaan baru" in text
    assert "Dibatalkan. Tidak ada yang dikirim." in text
    assert not (tmp_path / "uji" / "pengeluaran.json").exists()


def test_the_run_stops_at_the_budget(tmp_path):
    ai = FakeAI(by_file(CASES), usage=(20_000, 4_000, 6_000))
    names = list(synthetic.PILOT)

    # A reading costs US$0,0525 = Rp866,25, far past its estimate; the next
    # estimate is raised by as much, and would pass Rp1.200.
    report, text = run(tmp_path, ai, names, budget=Decimal(1200))

    assert len(ai.requests) == 1
    assert [f.verdict for f in report.files] == [
        "BENAR",
        "TIDAK DIJALANKAN",
        "TIDAK DIJALANKAN",
    ]
    assert report.spent_after == Decimal("866.25")
    assert "Berhenti: batas biaya tercapai." in text


def test_the_budget_holds_across_runs(tmp_path):
    ai = FakeAI(by_file(CASES), usage=(20_000, 4_000, 6_000))
    run(tmp_path, ai, ["oe-01-dasar.xlsx"], budget=Decimal(1200))

    report, _ = run(tmp_path, ai, ["rp-01-dasar.xlsx"], budget=Decimal(1200))

    assert len(ai.requests) == 1
    assert report.files[0].verdict == "TIDAK DIJALANKAN"


def test_a_dearer_model_reads_only_the_files_the_default_model_got_wrong(tmp_path):
    wrong = "oe-04-nomor-huruf.xlsx"

    def mostly_right(request):
        answer = by_file(CASES)(request)
        if json.loads(request.content)["file"] == wrong:
            answer["document_kind"] = "VENDOR_BID"
        return answer

    names = ["oe-01-dasar.xlsx", wrong]
    run(tmp_path, FakeAI(mostly_right), names)
    dearer = FakeAI(by_file(CASES))
    dearer.model = "gemini-pro-contoh"

    report, text = run(
        tmp_path,
        dearer,
        names,
        model="gemini-pro-contoh",
        price=Price(Decimal("2"), Decimal("12")),
    )

    assert [f.name for f in report.files] == [wrong]
    assert report.files[0].verdict == "BENAR"
    assert "hanya 1 berkas yang gagal" in text


def test_a_dearer_model_is_refused_before_any_file_failed(tmp_path):
    dearer = FakeAI(by_file(CASES))

    with pytest.raises(Refused, match="Belum ada berkas yang gagal"):
        run(
            tmp_path,
            dearer,
            ["oe-01-dasar.xlsx"],
            model="gemini-pro-contoh",
            price=Price(Decimal("2"), Decimal("12")),
        )
    assert dearer.requests == []


def test_an_unknown_price_or_a_missing_key_sends_nothing(tmp_path):
    ai = FakeAI(by_file(CASES))

    with pytest.raises(Refused, match="Harga model gemini-lain belum diketahui"):
        run(tmp_path, ai, ["oe-01-dasar.xlsx"], model="gemini-lain")
    with pytest.raises(Refused, match="Kunci Gemini belum diisi"):
        run(tmp_path, ai, ["oe-01-dasar.xlsx"], key_ready=False)
    assert ai.requests == []


def test_the_folder_must_lie_outside_every_repository(tmp_path):
    inside = tmp_path / "repo" / "uji"
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    ai = FakeAI(by_file(CASES))

    with pytest.raises(Refused, match="di dalam repo"):
        asyncio.run(
            run_synthetic(
                [CASES["oe-01-dasar.xlsx"]],
                ai,
                Options(folder=inside, model="gemini-3.8-flash", thinking_level="low"),
                confirm=lambda text: True,
                say=lambda line: None,
            )
        )
    assert ai.requests == []


def test_a_real_file_is_reported_without_its_content(tmp_path):
    case = CASES["oe-01-dasar.xlsx"]
    real = tmp_path / "Downloads" / "OE Pengadaan Rahasia.xlsx"
    real.parent.mkdir()
    real.write_bytes(case.content)
    ai = FakeAI(lambda request: answer_of(case))
    lines: list[str] = []

    report = asyncio.run(
        run_real(
            [real], ai, options(tmp_path), confirm=lambda q: True, say=lines.append
        )
    )

    (result,) = report.files
    assert result.name.startswith("asli-") and len(result.name) == 17
    assert result.verdict == "TERBACA"
    assert result.document_kind == "OE"
    # Bab I–III and sub-groups A, B; 3 + 4 + 4 + 3 items. The terbilang, date
    # and three signature lines are no part of the table.
    assert result.kinds == {"CATEGORY": 5, "ITEM": 14, "SUBTOTAL": 3, "TOTAL": 1}
    kept = [p.read_text() for p in (tmp_path / "uji" / "hasil").iterdir()]
    assert len(kept) == 2  # the report and its JSON
    for text in ("\n".join(lines), *kept):
        for content in ("Rahasia", "Rincian OE", "Mobilisasi", "8750000", "8.750.000"):
            assert content not in text
    # The request itself went out with the workbook, as an upload would.
    assert "Mobilisasi" in ai.requests[0].content


def labelled(answer_sheets, rows):
    """The reading's sheets with a failed check on each (sheet, row), none elsewhere."""
    out = copy.deepcopy(answer_sheets)
    for sheet in out:
        for row in sheet["rows"]:
            if (sheet["id"], row["sourceRow"]) in rows:
                row["checks"] = [{"code": "CONTOH", "reason": "Perlu dicek"}]
            else:
                row.pop("checks", None)
    return out


def read_with_key(name):
    reader = SpreadsheetReader(
        FakeAI(lambda request: answer_of(CASES[name])),
        external_allowed=True,
        max_bytes=10 * 1024 * 1024,
    )
    return asyncio.run(reader.read(CASES[name].content, name, None))


def test_labels_are_compared_with_the_errors_written_in_the_file():
    name = "oe-09-salah-hitung.xlsx"
    case = CASES[name]
    reading = read_with_key(name)
    # The key: row 13 has no volume, row 17 is miscalculated, and SUBTOTAL BAB
    # II (row 21) does not add up its Bab (row 15).
    assert {(label.check, label.rows) for label in case.labels} == {
        ("VOLUME_MISSING", (13,)),
        ("MATERIAL_AMOUNT", (17,)),
        ("GROUP_TOTAL", (15, 21)),
    }

    def check(rows):
        sheets = labelled(reading.sheets, {("Rincian OE", r) for r in rows})
        result = compare(
            case, reading.document_kind, reading.sheet_id, sheets, with_labels=True
        )
        return result.labels

    none = check(set())
    assert none.labelled is False
    assert sorted(none.missed) == ["GROUP_TOTAL", "MATERIAL_AMOUNT", "VOLUME_MISSING"]
    every = check({13, 17, 21, 27})
    assert every.missed == []
    # The TOTAL (row 27) sums the wrong SUBTOTAL: a label there is expected too.
    assert every.unexpected == 0
    extra = check({13, 17, 21, 10})
    assert extra.unexpected == 1


def test_labels_wait_for_the_checks_of_the_reader(tmp_path, monkeypatch):
    from scripts.spreadsheet_accuracy import compare as comparing
    from scripts.spreadsheet_accuracy import run as running

    for module in (comparing, running):
        monkeypatch.setattr(module, "labels_available", lambda: False)

    report, text = run(tmp_path, FakeAI(by_file(CASES)), ["oe-09-salah-hitung.xlsx"])

    assert report.labels is False
    assert report.files[0].comparison.labels is None
    assert "Berkas salah yang lolos tanpa label: belum tersedia" in text
    assert "Berkas benar yang tetap diberi label: belum tersedia" in text


# --- the command ----------------------------------------------------------------


@pytest.fixture
def command(tmp_path, monkeypatch):
    """`main` with the accuracy folder in a temporary place and Gemini
    replaced by a fake that answers from the key."""
    from scripts.spreadsheet_accuracy import __main__ as cli

    ai = FakeAI(by_file(CASES))
    monkeypatch.setattr(cli, "select_spreadsheet_client", lambda settings: ai)
    monkeypatch.setenv("PRISM_ACCURACY_DIR", str(tmp_path / "uji"))
    monkeypatch.setenv("PRISM_GEMINI_API_KEY", "kunci-palsu")
    return cli, ai


def test_the_tool_checks_itself_at_no_cost(command, capsys):
    cli, ai = command

    assert cli.main(["uji-alat"]) == 0

    out = capsys.readouterr().out
    assert "Alat bekerja: semua kunci jawaban terbaca benar." in out
    # Measured on the key's answers: a short line per row. An OE answered as
    # a real one was, its shallow text pointed to (oe-15), writes a longer one.
    (per_row,) = [line for line in out.splitlines() if "keluar per baris" in line]
    assert per_row.startswith("- Token keluar per baris (perkiraan): ")
    assert float(per_row.split(": ")[1].split(" ")[0].replace(",", ".")) < 11
    assert ai.requests == []


def test_the_trial_reads_three_files_after_a_yes(
    command, monkeypatch, tmp_path, capsys
):
    cli, ai = command
    monkeypatch.setattr("builtins.input", lambda prompt: "y")

    assert cli.main(["percobaan", "--anggaran", "10.000", "--kurs", "16.500"]) == 0

    out = capsys.readouterr().out
    assert len(ai.requests) == 3
    assert "Benar 3 dari 3 berkas" in out
    assert "dari batas Rp10.000" in out
    assert len(list((tmp_path / "uji" / "hasil").glob("*-percobaan.json"))) == 1


def test_kept_replies_alone_are_read_again_without_gemini(
    command, monkeypatch, tmp_path, capsys
):
    cli, ai = command
    run(tmp_path, FakeAI(by_file(CASES)), ["oe-01-dasar.xlsx"])
    monkeypatch.setenv("PRISM_GEMINI_API_KEY", "")
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("asked"))

    assert cli.main(["lengkap", "--tersimpan"]) == 0

    out = capsys.readouterr().out
    assert "  oe-02-rekap.xlsx" + " " * 22 + " belum tersimpan, dilewati" in out
    assert "Hanya jawaban tersimpan yang dibaca: tidak ada yang dikirim." in out
    assert "- oe-01-dasar.xlsx: BENAR;" in out
    assert "- oe-02-rekap.xlsx: TIDAK DIJALANKAN (belum tersimpan)" in out
    assert "Benar 1 dari 27 berkas; salah 0; gagal baca 0; tidak dijalankan 26" in out
    assert "dibayar sekarang Rp0" in out
    assert ai.requests == []


def test_the_full_run_can_read_only_the_files_named(
    command, monkeypatch, tmp_path, capsys
):
    cli, ai = command
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    named = ["oe-12-panjang.xlsx", "rp-10-panjang.xlsx"]

    assert cli.main(["lengkap", "--berkas", *named, "--anggaran", "10.000"]) == 0

    out = capsys.readouterr().out
    assert "Benar 2 dari 2 berkas" in out
    # oe-12 in two requests, rp-10 in three.
    assert len(ai.requests) == 5
    with pytest.raises(Refused, match="Tidak ada berkas sintetis bernama oe-99"):
        cli.main(["lengkap", "--berkas", "oe-99.xlsx"])


def test_the_trial_without_a_key_sends_nothing(command, monkeypatch):
    cli, ai = command
    monkeypatch.setenv("PRISM_GEMINI_API_KEY", "")

    with pytest.raises(Refused, match="Kunci Gemini belum diisi"):
        cli.main(["percobaan"])
    assert ai.requests == []


def test_the_key_and_budget_come_from_the_folder_the_guided_script_wrote(
    command, monkeypatch, tmp_path, capsys
):
    cli, ai = command
    monkeypatch.delenv("PRISM_GEMINI_API_KEY")
    folder = tmp_path / "uji"
    folder.mkdir()
    # As the guided script's write_env writes them.
    (folder / ".env").write_text(
        "PRISM_GEMINI_API_KEY='kunci-palsu'\n"
        "PRISM_ACCURACY_BUDGET='5000'\n"
        "PRISM_ACCURACY_KURS='17000'\n"
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "y")

    assert cli.main(["percobaan"]) == 0

    out = capsys.readouterr().out
    assert len(ai.requests) == 3
    assert "kurs Rp17.000/US$" in out
    assert "dari batas Rp5.000" in out


def with_unit_prices(sheets, shift=Decimal(0)):
    """Each item's unit prices worked out as amount ÷ volume (plus `shift`),
    marked as worked out."""
    out = copy.deepcopy(sheets)
    for sheet in out:
        for row in sheet["rows"]:
            if row["kind"] != "ITEM":
                continue
            volume = Decimal(row["volume"]["value"])
            prices = {}
            for side in ("material", "services"):
                amount = row[side]
                if amount["state"] == "VALUE":
                    value = Decimal(amount["value"]) / volume + shift
                    amount = {"state": "VALUE", "value": format(value, "f")}
                prices[side] = {**amount, "cell": row[side]["cell"], "derived": True}
            row["unitPrice"] = prices
    return out


def unmarked(sheets):
    out = copy.deepcopy(sheets)
    for sheet in out:
        for row in sheet["rows"]:
            for price in (row.get("unitPrice") or {}).values():
                price.pop("derived", None)
    return out


def test_a_unit_price_worked_out_from_the_amount_is_right_and_a_wrong_one_is_not():
    name = "rp-05-jumlah-saja.xlsx"
    reading = read_with_key(name)

    def right(sheets):
        return compare(
            CASES[name], reading.document_kind, reading.sheet_id, sheets
        ).right

    assert right(reading.sheets)
    assert right(with_unit_prices(reading.sheets))
    assert not right(with_unit_prices(reading.sheets, Decimal(1000)))
    # Worked out but not marked as worked out: it reads as a price in the file.
    assert not right(unmarked(with_unit_prices(reading.sheets)))


def test_a_dearer_model_stays_limited_once_the_default_price_is_unknown(tmp_path):
    dearer = FakeAI(by_file(CASES))

    # Gemini 3.8 Flash changes price on 1 January 2027, to a price not known yet.
    with pytest.raises(Refused, match="Belum ada berkas yang gagal"):
        run(
            tmp_path,
            dearer,
            ["oe-01-dasar.xlsx"],
            model="gemini-pro-contoh",
            price=Price(Decimal("2"), Decimal("12")),
            today=date(2027, 1, 2),
        )
    assert dearer.requests == []


def test_prices_are_read_with_a_decimal_point_and_rupiah_with_thousands(
    command, monkeypatch, tmp_path, capsys
):
    cli, ai = command
    monkeypatch.setattr("builtins.input", lambda prompt: "n")

    cli.main(
        [
            "percobaan",
            "--model",
            "gemini-murah-contoh",
            "--harga-masuk",
            "0.075",
            "--harga-keluar",
            "0,300",
            "--anggaran",
            "10.000",
        ]
    )

    out = capsys.readouterr().out
    # oe-02-rekap: ~5.268 in, and ~1.210 out (71 rows of 10, and 500 for
    # thinking), at US$0,075 and US$0,30 per million, Rp16.500 per US$:
    # Rp6,5 + Rp6,0 = Rp13.
    assert "oe-02-rekap.xlsx" in out
    assert "~1.210 keluar+berpikir, Rp13" in out
    assert "dari batas Rp10.000" in out
    assert ai.requests == []
