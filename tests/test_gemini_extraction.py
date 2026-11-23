"""Gemini as the Form A5 provider, with a fake HTTP transport: nothing leaves the
machine. Covers the printed-number reader, the translation of Gemini's reply,
retries, the fallback to the local reader, the one-reading-per-file cache, and
that the API key never reaches logs or errors."""

import asyncio
import base64
import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.modules.extraction.contracts import (
    ExtractionFailed,
    FormA5Candidate,
    ProviderOutput,
)
from app.modules.extraction.printed import printed_decimal
from app.modules.extraction.providers.fallback import WithFallback
from app.modules.extraction.providers.gemini import (
    DEFAULT_MODEL,
    MAX_LINES,
    REPLY_SCHEMA,
    GeminiProvider,
    translate,
)
from app.modules.extraction.providers.local import LocalReaderProvider
from app.modules.extraction.selection import select_provider, select_vendor_finder
from app.modules.extraction.service import FormA5Extraction
from app.modules.hea.infrastructure.local_extractor import LocalTextFormA5Extractor
from tests.test_form_a5_review import plain
from tests.test_local_form_a5_parser import synthetic_pdf
from tests.test_stored_documents import HTTPS, PROCUREMENT, blank_pdf, upload

KEY = "synthetic-gemini-key-0123456789"
PDF = b"%PDF-1.7 synthetic"
UNREADABLE_TABLE = "Tabel Komponen Biaya belum dapat dibaca; periksa Form A5."


def settings(**values) -> Settings:
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


# --- printed numbers ------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1,026,000,000", "1026000000"),
        ("586.500.000", "586500000"),
        ("Rp 2.099.221.815", "2099221815"),
        ("Rp1.026.000.000,00", "1026000000"),
        ("IDR 1,026,000,000.50", "1026000000.5"),
        ("Rp 1.000,-", "1000"),
        ("1.500", "1500"),
        ("1500,50", "1500.5"),
        ("0", "0"),
        ("-", "0"),
        ("Rp -", "0"),
        ("110 000 000", "110000000"),
    ],
)
def test_printed_money_is_read_by_code(text, expected):
    assert printed_decimal(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("52.00%", "0.52"),
        ("34,50%", "0.345"),
        ("85,47 %", "0.8547"),
        ("100%", "1"),
        ("0%", "0"),
        ("-", "0"),
        ("33,333%", "0.33333"),
    ],
)
def test_printed_percent_becomes_a_ratio(text, expected):
    assert printed_decimal(text, percent=True) == expected


@pytest.mark.parametrize(
    "text,percent",
    [
        (None, False),
        ("", False),
        ("abc", False),
        ("1,2,3", False),
        ("1.000.00", False),
        ("-1.000", False),
        ("(1.000)", False),
        ("1.000%", False),
        ("52", True),
        ("140%", True),
        ("1e5", False),
        ("1" * 30, False),
        (".5", False),
        ("5.", False),
    ],
)
def test_text_that_is_not_one_clear_number_is_not_read(text, percent):
    assert printed_decimal(text, percent=percent) is None


# --- translation ----------------------------------------------------------------


def cell(text, page=1):
    return {"text": text, "page": page}


def row(domestic, foreign, total, page=1):
    return {
        "domestic": cell(domestic, page),
        "foreign": cell(foreign, page),
        "total": cell(total, page),
    }


def reply_table():
    return {
        "goods": [
            {
                "name": "Bahan Baku / Material Langsung",
                **row("1,026,000,000", "574,000,000", "1,600,000,000"),
            },  # noqa: E501
            {
                "name": "Barang Jadi / Peralatan",
                **row("950,000,000", "1,250,000,000", "2,200,000,000"),
            },  # noqa: E501
        ],
        "services": [
            {"name": "Jasa Umum", **row("-", "-", "-")},
        ],
        "printed": {
            "goods": row("1,976,000,000", "1,824,000,000", "3,800,000,000"),
            "services": row("-", "-", "-"),
            "combined": row("1,976,000,000", "1,824,000,000", "3,800,000,000"),
            "offer_total": cell("3,910,000,000"),
        },
    }


def reply(**changes):
    body = {
        "vendor_name": cell("PT Contoh Sintetis Mandiri"),
        "hpb": cell("3,800,000,000"),
        "hpj": cell("-"),
        "knb": cell("110,000,000"),
        "tkdn_barang": cell("52.00%"),
        "tkdn_jasa": cell("-"),
        "komponen_biaya": reply_table(),
    }
    body.update(changes)
    return body


def test_a_complete_reply_becomes_a_candidate_with_quotes_and_pages():
    output = translate(reply())
    candidate = output.candidate
    assert candidate.vendor_name == "PT Contoh Sintetis Mandiri"
    assert candidate.vendor_quote == "PT Contoh Sintetis Mandiri"
    assert candidate.hpb.model_dump() == {
        "value": "3800000000",
        "quote": "3,800,000,000",
        "page": 1,
    }
    assert candidate.hpj.model_dump() == {"value": "0", "quote": "-", "page": 1}
    assert candidate.tkdn_barang.value == "0.52"
    assert candidate.tkdn_jasa.value == "0"
    table = candidate.komponen_biaya
    assert table is not None
    assert [line.name for line in table.goods] == [
        "Bahan Baku / Material Langsung",
        "Barang Jadi / Peralatan",
    ]
    assert table.goods[0].domestic.model_dump() == {
        "value": "1026000000",
        "quote": "1,026,000,000",
        "page": 1,
    }
    assert table.services[0].total.value == "0"
    assert table.printed.offer_total.value == "3910000000"
    assert output.warnings == ()


def test_a_reply_without_the_table_keeps_the_five_figures_without_warning():
    output = translate(reply(komponen_biaya=None))
    assert output.candidate.komponen_biaya is None
    assert output.candidate.knb.value == "110000000"
    assert output.warnings == ()


@pytest.mark.parametrize(
    "table",
    [
        "not a table",
        {**reply_table(), "goods": "lines"},
        {**reply_table(), "goods": [], "services": []},
        {**reply_table(), "printed": None},
        {
            **reply_table(),
            "goods": [{"name": "Material", **row("abc", None, "1")}],
        },
        {**reply_table(), "goods": [{"name": "", **row("1", "1", "2")}]},
        {**reply_table(), "goods": [{"name": "A\x00B", **row("1", "1", "2")}]},
        {**reply_table(), "goods": [{"name": "Material", **row(None, "1", "-ot")}]},
        # Filled from c = a + b, Dalam Negeri would be below zero.
        {**reply_table(), "goods": [{"name": "Material", **row(None, "5", "2")}]},
        {
            **reply_table(),
            "printed": {**reply_table()["printed"], "offer_total": cell("52%")},
        },
        {**reply_table(), "goods": [{"name": "M", **row("1", "1", "2")}] * 201},
    ],
)
def test_a_table_that_is_not_shaped_like_form_a5_is_dropped_with_a_warning(table):
    output = translate(reply(komponen_biaya=table))
    assert output.candidate.komponen_biaya is None
    assert output.warnings == (UNREADABLE_TABLE,)
    # The five figures stay.
    assert output.candidate.hpb.value == "3800000000"
    assert output.candidate.tkdn_barang.value == "0.52"


@pytest.mark.parametrize(
    ("printed", "expected"),
    [
        # A real Form A5 prints "-" as Luar Negeri; the reader saw nothing or "_".
        (("312,960,000", None, "312,960,000"), ("312960000", "0", "312960000")),
        (("312,960,000", "_", "312,960,000"), ("312960000", "0", "312960000")),
        ((None, "76,724,509", "196,311,272"), ("119586763", "76724509", "196311272")),
        (("119,586,763", "76,724,509", "-ot"), ("119586763", "76724509", "196311272")),
    ],
)
def test_one_unread_cell_of_a_line_is_filled_from_c_equals_a_plus_b(printed, expected):
    table = reply_table()
    table["services"] = [{"name": "Biaya Manajemen Proyek", **row(*printed)}]
    output = translate(reply(komponen_biaya=table))
    assert output.warnings == ()
    (line,) = output.candidate.komponen_biaya.services
    assert (line.domestic.value, line.foreign.value, line.total.value) == expected
    filled = [
        cell for cell in (line.domestic, line.foreign, line.total) if cell.page is None
    ]
    assert [cell.quote for cell in filled] == ["Dihitung dari c = a + b"]


def test_a_figure_that_is_not_a_number_keeps_its_quote_and_warns():
    output = translate(
        reply(
            hpb=cell("tiga miliar"),
            tkdn_barang=cell("152%"),
            knb={"text": 7, "page": 1},
            hpj={"text": "-", "page": "satu"},
        )
    )
    candidate = output.candidate
    assert candidate.hpb.model_dump() == {
        "value": None,
        "quote": "tiga miliar",
        "page": 1,
    }
    assert candidate.tkdn_barang.value is None
    assert candidate.tkdn_barang.quote == "152%"
    assert candidate.knb.model_dump() == {"value": None, "quote": None, "page": None}
    # A page that is not a page number is dropped; the value stays.
    assert candidate.hpj.model_dump() == {"value": "0", "quote": "-", "page": None}
    assert output.warnings == (
        "Nilai hpb tidak terbaca sebagai angka; periksa Form A5.",
        "Nilai tkdn_barang tidak terbaca sebagai angka; periksa Form A5.",
    )


def test_a_vendor_name_with_control_characters_is_not_handed_over():
    candidate = translate(reply(vendor_name=cell("PT A\x07B"))).candidate
    assert candidate.vendor_name is None


@pytest.mark.parametrize(
    "body",
    [
        [],
        "text",
        {key: cell(None) for key in ("vendor_name", "hpb", "hpj", "knb")}
        | {"tkdn_barang": cell(None), "tkdn_jasa": cell(None), "komponen_biaya": None},
    ],
)
def test_a_reply_with_nothing_read_is_a_failure(body):
    with pytest.raises(ExtractionFailed) as failure:
        translate(body)
    assert failure.value.code == "INVALID_EXTRACTION"


# --- HTTP -----------------------------------------------------------------------


def answer(body, finish="STOP"):
    return httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "finishReason": finish,
                    "content": {"parts": [{"text": json.dumps(body)}]},
                }
            ]
        },
    )


class Script:
    """A fake Gemini endpoint answering from a list, one response per call."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class Sleeps:
    def __init__(self):
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def gemini(script, **options) -> GeminiProvider:
    options.setdefault("sleep", Sleeps())
    return GeminiProvider(
        KEY, DEFAULT_MODEL, transport=httpx.MockTransport(script), **options
    )


def test_the_request_sends_the_pdf_inline_with_the_key_in_a_header_only():
    script = Script(answer(reply()))
    output = asyncio.run(gemini(script).extract(PDF))
    assert output.candidate.hpb.value == "3800000000"
    request = script.requests[0]
    assert request.headers["x-goog-api-key"] == KEY
    assert KEY not in str(request.url)
    assert request.url.path == f"/v1beta/models/{DEFAULT_MODEL}:generateContent"
    body = json.loads(request.content)
    inline = body["contents"][0]["parts"][0]["inlineData"]
    assert inline["mimeType"] == "application/pdf"
    assert base64.b64decode(inline["data"]) == PDF
    config = body["generationConfig"]
    assert config["responseMimeType"] == "application/json"
    assert "komponen_biaya" in config["responseJsonSchema"]["properties"]
    assert config["thinkingConfig"] == {"thinkingLevel": "low"}
    # Sampling parameters are deprecated on current models.
    assert "temperature" not in config
    assert "untrusted evidence" in body["systemInstruction"]["parts"][0]["text"]


def test_a_rate_limit_is_retried_after_a_pause_then_succeeds():
    sleeps = Sleeps()
    script = Script(
        httpx.Response(429, headers={"Retry-After": "3"}, text="quota"),
        answer(reply()),
    )
    output = asyncio.run(gemini(script, sleep=sleeps).extract(PDF))
    assert output.candidate.knb.value == "110000000"
    assert len(script.requests) == 2
    assert len(sleeps.delays) == 1 and 3 <= sleeps.delays[0] <= 4


def test_a_retry_delay_in_the_error_body_is_honoured():
    sleeps = Sleeps()
    details = {
        "error": {
            "code": 429,
            "status": "RESOURCE_EXHAUSTED",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.RetryInfo",
                    "retryDelay": "5s",
                }
            ],
        }
    }
    script = Script(httpx.Response(429, json=details), answer(reply()))
    asyncio.run(gemini(script, sleep=sleeps).extract(PDF))
    assert 5 <= sleeps.delays[0] <= 6


@pytest.mark.parametrize(
    "first",
    [
        httpx.Response(500),
        httpx.Response(503),
        httpx.Response(504),
        httpx.ConnectError("network down"),
        httpx.ReadTimeout("slow"),
    ],
)
def test_temporary_failures_are_retried(first):
    script = Script(first, answer(reply()))
    output = asyncio.run(gemini(script).extract(PDF))
    assert output.candidate.vendor_name == "PT Contoh Sintetis Mandiri"
    assert len(script.requests) == 2


def test_retries_are_limited_then_the_provider_gives_up():
    sleeps = Sleeps()
    script = Script(*(httpx.Response(503) for _ in range(5)))
    with pytest.raises(ExtractionFailed) as failure:
        asyncio.run(gemini(script, sleep=sleeps, max_attempts=3).extract(PDF))
    assert failure.value.code == "PROVIDER_UNAVAILABLE"
    assert len(script.requests) == 3
    assert len(sleeps.delays) == 2 and sleeps.delays[0] < sleeps.delays[1]


def test_a_pause_beyond_the_deadline_is_not_waited_for():
    sleeps = Sleeps()
    script = Script(httpx.Response(429, headers={"Retry-After": "120"}))
    with pytest.raises(ExtractionFailed) as failure:
        asyncio.run(gemini(script, sleep=sleeps, deadline_seconds=40).extract(PDF))
    assert failure.value.code == "PROVIDER_UNAVAILABLE"
    assert sleeps.delays == [] and len(script.requests) == 1


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404])
def test_a_refused_request_is_not_retried(status):
    script = Script(httpx.Response(status), answer(reply()))
    with pytest.raises(ExtractionFailed) as failure:
        asyncio.run(gemini(script).extract(PDF))
    assert failure.value.code == "PROVIDER_REJECTED"
    assert len(script.requests) == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"candidates": []}),
        httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}),
        answer(reply(), finish="MAX_TOKENS"),
        answer(reply(), finish="SAFETY"),
        httpx.Response(
            200,
            json={
                "candidates": [
                    {"finishReason": "STOP", "content": {"parts": [{"text": "{"}]}}
                ]
            },
        ),
        httpx.Response(200, content=b"x" * (600 * 1024)),
    ],
)
def test_a_broken_reply_is_invalid_and_not_retried(response):
    script = Script(response, answer(reply()))
    with pytest.raises(ExtractionFailed) as failure:
        asyncio.run(gemini(script).extract(PDF))
    assert failure.value.code == "INVALID_EXTRACTION"
    assert len(script.requests) == 1


def test_thought_parts_are_not_read_as_the_answer():
    response = httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "parts": [
                            {"text": "thinking about it", "thought": True},
                            {"text": json.dumps(reply())},
                        ]
                    },
                }
            ]
        },
    )
    output = asyncio.run(gemini(Script(response)).extract(PDF))
    assert output.candidate.hpb.value == "3800000000"


@pytest.mark.parametrize("key,model", [("", DEFAULT_MODEL), (KEY, "../x"), (KEY, "")])
def test_without_a_usable_key_or_model_nothing_is_sent(key, model):
    script = Script()
    provider = GeminiProvider(key, model, transport=httpx.MockTransport(script))
    with pytest.raises(ExtractionFailed) as failure:
        asyncio.run(provider.extract(PDF))
    assert failure.value.code == "PROVIDER_NOT_CONFIGURED"
    assert script.requests == []


def test_requests_to_gemini_at_the_same_time_are_limited():
    running = 0
    most = 0

    async def respond(request):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        return answer(reply())

    provider = GeminiProvider(
        KEY, DEFAULT_MODEL, transport=httpx.MockTransport(respond), concurrency=2
    )

    async def run():
        return await asyncio.gather(*(provider.extract(PDF) for _ in range(5)))

    assert len(asyncio.run(run())) == 5
    assert most == 2


def test_the_key_never_reaches_logs_or_errors(caplog):
    caplog.set_level(logging.DEBUG)
    script = Script(
        httpx.Response(429, text=f"bad key {KEY}"),
        httpx.ConnectError(f"refused {KEY}"),
        httpx.Response(403, text=f"denied {KEY}"),
    )
    extraction = FormA5Extraction(gemini(script))
    result = asyncio.run(extraction.run(PDF))
    assert result.status == "FAILED"
    assert result.failure_code == "PROVIDER_REJECTED"
    assert KEY not in caplog.text
    assert KEY not in result.model_dump_json()
    assert "GEMINI_REQUEST_FAILED" in caplog.text
    assert KEY not in repr(settings(PRISM_GEMINI_API_KEY=KEY))


# --- fallback -------------------------------------------------------------------


class Local:
    name = "local"

    def __init__(self, fail: str | None = None):
        self.calls = 0
        self.fail = fail

    async def extract(self, content):
        self.calls += 1
        if self.fail:
            raise ExtractionFailed(self.fail)
        return translate_local()


def translate_local() -> ProviderOutput:
    return ProviderOutput(
        candidate=FormA5Candidate.model_validate(
            {
                "vendor_name": "PT Lokal",
                "vendor_quote": "PT Lokal",
                **{
                    f: {"value": "1", "quote": "1", "page": 1}
                    for f in ("hpb", "hpj", "knb")
                },
                "tkdn_barang": {"value": "0.5", "quote": "50%", "page": 1},
                "tkdn_jasa": {"value": "0.5", "quote": "50%", "page": 1},
            }
        )
    )


def test_a_gemini_that_keeps_failing_falls_back_to_the_local_reader(caplog):
    local = Local()
    script = Script(*(httpx.Response(503) for _ in range(3)))
    extraction = FormA5Extraction(WithFallback(gemini(script), local))
    result = asyncio.run(extraction.run(PDF))
    assert result.status == "EXTRACTED"
    # The candidate names the provider that actually read it.
    assert result.provider == "local"
    assert result.candidate is not None and result.candidate.vendor_name == "PT Lokal"
    assert local.calls == 1
    assert "FORM_A5_FALLBACK primary=gemini code=PROVIDER_UNAVAILABLE" in caplog.text


def test_an_invalid_gemini_reply_falls_back_to_the_local_reader():
    local = Local()
    extraction = FormA5Extraction(
        WithFallback(gemini(Script(httpx.Response(200, text="?"))), local)
    )
    result = asyncio.run(extraction.run(PDF))
    assert result.provider == "local" and result.status == "EXTRACTED"


def test_gemini_success_is_recorded_as_gemini_without_the_local_reader():
    local = Local()
    extraction = FormA5Extraction(WithFallback(gemini(Script(answer(reply()))), local))
    result = asyncio.run(extraction.run(PDF))
    assert result.provider == "gemini"
    assert local.calls == 0


def test_when_both_fail_the_upload_still_gets_a_failed_result():
    script = Script(httpx.Response(503), httpx.Response(503), httpx.Response(503))
    extraction = FormA5Extraction(
        WithFallback(gemini(script), Local(fail="UNSUPPORTED_LAYOUT"))
    )
    result = asyncio.run(extraction.run(PDF))
    assert result.status == "FAILED"
    assert result.provider == "gemini"
    assert result.failure_code == "PROVIDER_UNAVAILABLE"
    assert result.candidate is None


def test_a_crash_inside_gemini_also_falls_back():
    class Crashing:
        name = "gemini"

        async def extract(self, content):
            raise RuntimeError("bug")

    result = asyncio.run(FormA5Extraction(WithFallback(Crashing(), Local())).run(PDF))
    assert result.provider == "local"


def test_the_real_local_reader_is_the_fallback_on_a_synthetic_pdf():
    script = Script(httpx.Response(503), httpx.Response(503), httpx.Response(503))
    provider = WithFallback(
        gemini(script), LocalReaderProvider(LocalTextFormA5Extractor())
    )
    result = asyncio.run(FormA5Extraction(provider).run(synthetic_pdf()))
    assert result.provider == "local"
    assert result.candidate is not None and result.candidate.hpb.value == "1000"


# --- one reading per file ---------------------------------------------------------


class Counting:
    """A provider whose every reading differs, as a model's may."""

    name = "gemini"

    def __init__(self):
        self.calls = 0

    async def extract(self, content):
        self.calls += 1
        await asyncio.sleep(0)
        return ProviderOutput(
            candidate=FormA5Candidate.model_validate(
                {
                    **translate_local().candidate.model_dump(mode="json"),
                    "knb": {"value": str(self.calls), "quote": None, "page": None},
                }
            )
        )


def test_the_same_pdf_is_read_once_and_gets_the_same_candidate():
    provider = Counting()
    extraction = FormA5Extraction(provider)
    first = asyncio.run(extraction.run(PDF))
    second = asyncio.run(extraction.run(PDF))
    assert provider.calls == 1
    assert first == second
    asyncio.run(extraction.run(PDF + b" other"))
    assert provider.calls == 2


def test_the_same_pdf_at_the_same_time_is_read_once():
    provider = Counting()
    extraction = FormA5Extraction(provider)

    async def run():
        return await asyncio.gather(*(extraction.run(PDF) for _ in range(4)))

    results = asyncio.run(run())
    assert provider.calls == 1
    assert len({r.model_dump_json() for r in results}) == 1


def test_a_failed_reading_is_kept_too_so_both_paths_agree():
    class Failing:
        name = "gemini"
        calls = 0

        async def extract(self, content):
            Failing.calls += 1
            raise ExtractionFailed("PROVIDER_UNAVAILABLE")

    extraction = FormA5Extraction(Failing())
    asyncio.run(extraction.run(PDF))
    asyncio.run(extraction.run(PDF))
    assert Failing.calls == 1


def test_kept_readings_expire_and_are_bounded():
    now = [0.0]
    provider = Counting()
    extraction = FormA5Extraction(
        provider, cache_entries=2, cache_seconds=60, clock=lambda: now[0]
    )
    asyncio.run(extraction.run(b"a"))
    now[0] = 59
    asyncio.run(extraction.run(b"a"))
    assert provider.calls == 1
    now[0] = 61
    asyncio.run(extraction.run(b"a"))
    assert provider.calls == 2
    asyncio.run(extraction.run(b"b"))
    asyncio.run(extraction.run(b"c"))
    # "a" was the oldest of three; only two are kept.
    asyncio.run(extraction.run(b"a"))
    assert provider.calls == 5


def test_a_cancelled_request_does_not_lose_the_reading():
    provider = Counting()
    extraction = FormA5Extraction(provider)

    async def run():
        task = asyncio.ensure_future(extraction.run(PDF))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return await extraction.run(PDF)

    result = asyncio.run(run())
    assert result.status == "EXTRACTED"
    assert provider.calls == 1


# --- settings and selection -------------------------------------------------------


def test_gemini_settings_use_prism_names_and_keep_the_old_ones():
    new = settings(PRISM_GEMINI_API_KEY="a", PRISM_GEMINI_MODEL="gemini-x")
    old = settings(GEMINI_API_KEY="b", DOCUMENT_AI_MODEL="gemini-y")
    assert new.gemini_api_key.get_secret_value() == "a"
    assert new.gemini_model == "gemini-x"
    assert old.gemini_api_key.get_secret_value() == "b"
    assert old.gemini_model == "gemini-y"


def test_gemini_settings_read_the_environment(monkeypatch):
    monkeypatch.setenv("PRISM_GEMINI_API_KEY", "from-env")
    monkeypatch.setenv("PRISM_GEMINI_MODEL", "")
    chosen = settings()
    assert chosen.gemini_api_key.get_secret_value() == "from-env"
    # A blank model means the stable default, not "unconfigured".
    assert chosen.gemini_model == DEFAULT_MODEL


def test_allowed_gemini_falls_back_to_the_local_reader():
    provider = select_provider(
        settings(
            extraction_provider="gemini",
            extraction_external_allowed=True,
            PRISM_GEMINI_API_KEY=KEY,
        ),
        LocalTextFormA5Extractor(),
    )
    assert isinstance(provider, WithFallback)
    assert provider.name == "gemini"
    assert isinstance(provider.primary, GeminiProvider)
    assert isinstance(provider.fallback, LocalReaderProvider)


# --- through the API ----------------------------------------------------------------


TABLE_CANDIDATE = {
    **translate_local().candidate.model_dump(mode="json"),
    "komponen_biaya": translate(reply()).candidate.model_dump(mode="json")[
        "komponen_biaya"
    ],
}


class Drifting:
    """Reads the table differently each time, as a model may on a second call."""

    name = "gemini"

    def __init__(self):
        self.calls = 0

    async def extract(self, content):
        self.calls += 1
        candidate = json.loads(json.dumps(TABLE_CANDIDATE))
        line = candidate["komponen_biaya"]["goods"][0]["total"]
        line["value"] = str(1_600_000_000 + self.calls)
        return ProviderOutput(candidate=FormA5Candidate.model_validate(candidate))


def test_drop_area_then_upload_use_one_reading_and_the_review_is_accepted(
    database, tmp_path, session_for
):
    provider = Drifting()
    app = create_app(
        settings(upload_root=tmp_path / "runtime"),
        database=database,
        form_a5_provider=provider,
    )
    pdf = blank_pdf(marker="gemini")
    with TestClient(app, base_url=HTTPS) as client:
        session_for(client)
        read = client.post(
            "/api/form-a5/extractions",
            content=pdf,
            headers={"Content-Type": "application/pdf", "X-Document-Filename": "a.pdf"},
        ).json()
        procurement = client.post("/api/procurements", json=PROCUREMENT).json()
        vendor = client.post(
            f"/api/procurements/{procurement['id']}/vendors", json={"name": "PT Satu"}
        ).json()
        stored = upload(client, procurement["id"], vendor["id"], pdf)
        assert stored.status_code == 201, stored.text
        document = stored.json()
        assert document["extraction"]["candidate"] == read["candidate"]
        assert document["extraction"]["provider"] == "gemini"
        values = {
            "hpb": "3800000000",
            "hpj": "0",
            "knb": "1",
            "tkdn_barang": "0.5",
            "tkdn_jasa": "0.5",
        }
        saved = client.put(
            f"/api/procurements/{procurement['id']}/documents/{document['id']}/review",
            json={
                "expected_revision": document["review"]["revision"],
                "values": values,
                "komponen_biaya": plain(read["candidate"]["komponen_biaya"]),
            },
        )
    assert saved.status_code == 200, saved.text
    assert provider.calls == 1


def _walk(node):
    yield node
    if isinstance(node, dict):
        for child in node.values():
            yield from _walk(child)
    elif isinstance(node, list):
        for child in node:
            yield from _walk(child)


def test_reply_schema_stays_simple_enough_for_google():
    """Google refuses a schema with bounded nested arrays or anyOf as too
    complex to serve (400); the line limit is applied when translating."""
    keys = {
        key for node in _walk(REPLY_SCHEMA) if isinstance(node, dict) for key in node
    }
    assert "maxItems" not in keys
    assert "anyOf" not in keys


def test_translate_still_limits_the_lines():
    cell = {"text": "Rp 1", "page": 1}
    row = {"domestic": cell, "foreign": cell, "total": cell}
    line = {"name": "Item", **row}
    reply = {
        "vendor_name": cell,
        "komponen_biaya": {
            "goods": [line] * (MAX_LINES + 1),
            "services": [],
            "printed": {
                "goods": row,
                "services": row,
                "combined": row,
                "offer_total": cell,
            },
        },
    }
    output = translate(reply)
    assert output.candidate.komponen_biaya is None
    assert UNREADABLE_TABLE in output.warnings


# --- the Vendor of a Rincian Penawaran --------------------------------------------


LINES = ["RINCIAN PENAWARAN HARGA", "Kepada: PT Pertamina Fiktif", "PT Penyedia Fiktif"]


def test_only_the_lines_given_are_sent_and_the_vendor_is_read_from_the_reply(
    caplog,
):
    caplog.set_level(logging.DEBUG)
    script = Script(answer({"vendor_name": "PT Penyedia Fiktif"}))
    found = asyncio.run(gemini(script).find_vendor(LINES))
    assert found == "PT Penyedia Fiktif"
    (request,) = script.requests
    body = json.loads(request.content)
    (user,) = body["contents"]
    # Text only: no workbook goes out, just the lines, one per row.
    assert [list(part) for part in user["parts"]] == [["text"]]
    assert "\n".join(LINES) in user["parts"][0]["text"]
    assert request.headers["x-goog-api-key"] == KEY
    instruction = body["systemInstruction"]["parts"][0]["text"]
    assert "untrusted" in instruction and "Pertamina" in instruction
    schema = body["generationConfig"]["responseJsonSchema"]
    assert schema["required"] == ["vendor_name"]
    assert "PT Penyedia Fiktif" not in caplog.text and KEY not in caplog.text


@pytest.mark.parametrize(
    "reply",
    [
        {"vendor_name": None},
        {"vendor_name": "   "},
        {"vendor_name": "PT\x00Rusak"},
        {"vendor_name": "x" * 201},
        {"other": "PT Penyedia Fiktif"},
    ],
)
def test_a_reply_without_a_clean_vendor_name_is_not_found(reply):
    assert asyncio.run(gemini(Script(answer(reply))).find_vendor(LINES)) is None


def test_a_failing_gemini_fails_the_vendor_reading_like_form_a5():
    script = Script(httpx.Response(403, text="denied"))
    with pytest.raises(ExtractionFailed):
        asyncio.run(gemini(script).find_vendor(LINES))


def test_the_vendor_reader_is_gemini_only_where_gemini_reads_form_a5():
    allowed = {"extraction_external_allowed": True, "PRISM_GEMINI_API_KEY": KEY}
    assert (
        select_vendor_finder(settings(extraction_provider="local", **allowed)) is None
    )
    assert select_vendor_finder(settings(extraction_provider="gemini")) is None
    assert isinstance(
        select_vendor_finder(settings(extraction_provider="gemini", **allowed)),
        GeminiProvider,
    )
