"""The Form A5 extraction seam: provider selection, the local reader's
translation into the PRISM candidate, and failures that never escape."""

import asyncio

import pytest

from app.core.config import Settings
from app.modules.documents.contracts import DocumentError
from app.modules.extraction.contracts import (
    ExtractionFailed,
    FormA5Candidate,
    ProviderOutput,
)
from app.modules.extraction.providers.disabled import DisabledProvider
from app.modules.extraction.providers.fallback import WithFallback
from app.modules.extraction.providers.gemini import GeminiProvider
from app.modules.extraction.providers.local import LocalReaderProvider, translate
from app.modules.extraction.providers.novita import NovitaProvider
from app.modules.extraction.selection import select_provider
from app.modules.extraction.service import FormA5Extraction
from app.modules.hea.contracts.diagnostics import ExtractionOutcome
from app.modules.hea.infrastructure.local_extractor import LocalTextFormA5Extractor
from tests.test_local_form_a5_parser import synthetic_pdf


def settings(**values) -> Settings:
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


def field(raw, normalized, status="EXTRACTED", page=1):
    return {
        "raw_value": raw,
        "normalized_value": normalized,
        "extraction_status": status,
        "source": {"document_id": "d", "page": page, "raw_text": f"x: {raw}"}
        if raw is not None
        else None,
    }


def outcome(notes=(), vendor="PT Contoh", **fields):
    values = {
        "hpb": field("1.000", "1000"),
        "hpj": field("2.000", "2000"),
        "knb": field("50", "50"),
        "tkdn_barang": field("40,00%", "0.4"),
        "tkdn_jasa": field("60,00%", "0.6"),
    }
    values.update(fields)
    return ExtractionOutcome.model_validate(
        {
            "payload": {**values, "detected_vendor_name": vendor},
            "notes": list(notes),
        }
    )


# --- selection --------------------------------------------------------------


def test_the_local_reader_is_the_default_provider():
    assert settings().extraction_provider == "local"
    assert isinstance(
        select_provider(settings(), LocalTextFormA5Extractor()), LocalReaderProvider
    )


@pytest.mark.parametrize("name", ["novita", "gemini"])
def test_external_providers_are_registered_but_off_without_permission(name):
    provider = select_provider(
        settings(extraction_provider=name, GEMINI_API_KEY="k", DOCUMENT_AI_MODEL="m"),
        LocalTextFormA5Extractor(),
    )
    assert isinstance(provider, DisabledProvider)
    assert provider.name == name
    with pytest.raises(ExtractionFailed) as failure:
        asyncio.run(provider.extract(b"%PDF-"))
    assert failure.value.code == "PROVIDER_DISABLED"


def test_allowed_external_providers_are_built_from_settings():
    reader = LocalTextFormA5Extractor()
    gemini = select_provider(
        settings(extraction_provider="gemini", extraction_external_allowed=True), reader
    )
    novita = select_provider(
        settings(
            extraction_provider="novita",
            extraction_external_allowed=True,
            novita_url="http://127.0.0.1:9",
            novita_model="m",
        ),
        reader,
    )
    assert isinstance(gemini, WithFallback)
    assert isinstance(gemini.primary, GeminiProvider)
    assert isinstance(novita, NovitaProvider)


def test_novita_fails_closed_until_its_translator_exists():
    for provider, code in (
        (NovitaProvider("", ""), "PROVIDER_NOT_CONFIGURED"),
        (NovitaProvider("http://127.0.0.1:9", "m"), "PROVIDER_NOT_AVAILABLE"),
    ):
        with pytest.raises(ExtractionFailed) as failure:
            asyncio.run(provider.extract(b"%PDF-"))
        assert failure.value.code == code


def test_gemini_without_key_fails_closed_without_a_network_call():
    # The local reader gets its turn; on this non-PDF it fails too.
    provider = select_provider(
        settings(extraction_provider="gemini", extraction_external_allowed=True),
        LocalTextFormA5Extractor(),
    )
    with pytest.raises(ExtractionFailed) as failure:
        asyncio.run(provider.extract(b"%PDF-"))
    assert failure.value.code == "PROVIDER_NOT_CONFIGURED"


# --- the local reader's translation ------------------------------------------


def test_local_output_becomes_a_candidate_with_quote_and_page():
    output = translate(outcome())
    candidate = output.candidate
    assert candidate.vendor_name == "PT Contoh"
    assert candidate.hpb.model_dump() == {"value": "1000", "quote": "1.000", "page": 1}
    assert candidate.tkdn_barang.model_dump() == {
        "value": "0.4",
        "quote": "40,00%",
        "page": 1,
    }
    # The local reader does not read Komponen Biaya.
    assert candidate.komponen_biaya is None
    assert output.warnings == ()


def test_unclear_figures_keep_their_quote_but_no_value():
    output = translate(
        outcome(
            hpb=field("1.000", None, status="AMBIGUOUS"),
            knb=field("abc", None, status="INVALID"),
            hpj=field(None, None, status="MISSING"),
            notes=[{"code": "SUBTOTAL_MISMATCH", "field": "subtotal"}],
        )
    )
    candidate = output.candidate
    assert candidate.hpb.model_dump() == {"value": None, "quote": "1.000", "page": 1}
    assert candidate.knb.value is None and candidate.knb.quote == "abc"
    assert candidate.hpj.model_dump() == {"value": None, "quote": None, "page": None}
    assert output.warnings == (
        "Nilai hpb terbaca lebih dari satu; periksa Form A5.",
        "Nilai knb tidak terbaca sebagai angka; periksa Form A5.",
        "Sub jumlah pada Form A5 tidak cocok; periksa angka.",
    )


def test_a_ratio_above_one_is_not_handed_over():
    candidate = translate(outcome(tkdn_jasa=field("140%", "1.4"))).candidate
    assert candidate.tkdn_jasa.value is None


def test_a_document_the_reader_cannot_read_is_a_failure():
    missing = {
        name: field(None, None, status="MISSING")
        for name in ("hpb", "hpj", "knb", "tkdn_barang", "tkdn_jasa")
    }
    with pytest.raises(ExtractionFailed) as failure:
        translate(
            outcome(
                notes=[{"code": "UNSUPPORTED_LAYOUT", "field": "document"}],
                vendor=None,
                **missing,
            )
        )
    assert failure.value.code == "UNSUPPORTED_LAYOUT"


def test_the_local_reader_reads_a_synthetic_pdf_end_to_end():
    provider = LocalReaderProvider(LocalTextFormA5Extractor())
    output = asyncio.run(provider.extract(synthetic_pdf()))
    assert output.candidate.hpb.value == "1000"
    assert output.candidate.hpb.page == 1


def test_waiting_uploads_take_turns_instead_of_failing():
    class Slow:
        running = 0
        most = 0

        async def extract_with_diagnostics(self, *, document_id, pdf_content):
            Slow.running += 1
            Slow.most = max(Slow.most, Slow.running)
            await asyncio.sleep(0.01)
            Slow.running -= 1
            return outcome()

    provider = LocalReaderProvider(Slow())  # pyright: ignore[reportArgumentType]

    async def run():
        return await asyncio.gather(*(provider.extract(b"") for _ in range(3)))

    assert len(asyncio.run(run())) == 3
    assert Slow.most == 1


def test_reader_errors_become_failure_codes():
    class Broken:
        async def extract_with_diagnostics(self, *, document_id, pdf_content):
            raise DocumentError("EXTRACTION_TIMEOUT", 503)

    provider = LocalReaderProvider(Broken())  # pyright: ignore[reportArgumentType]
    with pytest.raises(ExtractionFailed) as failure:
        asyncio.run(provider.extract(b""))
    assert failure.value.code == "EXTRACTION_TIMEOUT"


# --- the seam ---------------------------------------------------------------


class Fixed:
    name = "fixed"

    def __init__(self, candidate):
        self.candidate = candidate

    async def extract(self, content):
        return ProviderOutput(candidate=self.candidate)


def test_gaps_in_a_candidate_become_review_warnings():
    candidate = FormA5Candidate.model_validate(
        {
            "vendor_name": None,
            "vendor_quote": None,
            "hpb": {"value": "1", "quote": None, "page": None},
            "hpj": {"value": None, "quote": None, "page": None},
            "knb": {"value": "1", "quote": "1", "page": 1},
            "tkdn_barang": {"value": "0.1", "quote": "10%", "page": 1},
            "tkdn_jasa": {"value": "0.1", "quote": "10%", "page": 1},
        }
    )
    result = asyncio.run(FormA5Extraction(Fixed(candidate)).run(b""))
    assert result.status == "EXTRACTED"
    assert result.warnings == (
        "Nama vendor belum dapat dipastikan; periksa Form A5.",
        "Bukti sumber hpb perlu diperiksa.",
        "Nilai hpj perlu dilengkapi dari dokumen sumber.",
    )


def test_a_crashing_provider_is_a_failed_result_and_logs_no_content(caplog):
    class Crashing:
        name = "crashing"

        async def extract(self, content):
            raise ValueError("Rp 1.234.567 PT Rahasia")

    result = asyncio.run(FormA5Extraction(Crashing()).run(b""))
    assert result.status == "FAILED"
    assert result.candidate is None
    assert result.failure_code == "PROVIDER_ERROR"
    assert "Rahasia" not in caplog.text and "1.234.567" not in caplog.text


def test_cancellation_is_not_swallowed():
    class Cancelled:
        name = "cancelled"

        async def extract(self, content):
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(FormA5Extraction(Cancelled()).run(b""))
