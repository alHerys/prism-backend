"""Acuan Mirip (DEC-031) through `POST /api/bank/estimate`, against PostgreSQL,
with a fake embedder: Gemini is never called. Scores come from hand-written
vectors whose cosine with the searched text is given below. Every value here
is invented."""

import asyncio
import copy
import logging
import math
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.modules.bank_data_oe.application.similar import EmbeddingFailed
from tests.test_bank_data_oe import HISTORICAL_SHEET, item, publish_sheet
from tests.test_spreadsheet_documents import SHEET
from tests.test_spreadsheet_documents import confirm as confirm_oe
from tests.test_spreadsheet_documents import upload as upload_oe
from tests.test_stored_documents import HTTPS, PROCUREMENT

SEARCHED = "katup gerbang 6 inci"
BRASS = "katup kuningan 6 inci"
DIAMETER = "Gate valve 150# diameter 6 inci"
ANSI = "Gate valve ANSI 150 flanged dia. 6 inci"
EIGHT = "Gate valve 150# diameter 8 inci"
TEE = "Tee diameter 6 inci"
FLANGED = "Gate valve flanged diameter 6 inci"


def at(score):
    """A vector whose cosine with a searched text's [1, 0, 0] is `score`."""
    return [score, math.sqrt(1 - score * score), 0.0]


VECTORS = {
    SEARCHED: [1.0, 0.0, 0.0],
    BRASS: [1.0, 0.0, 0.0],
    FLANGED: at(0.85),
    DIAMETER: at(0.8),
    ANSI: at(0.79),
    TEE: at(0.77),
    # Closest of all, but 8 inci is not 6 inci.
    EIGHT: at(0.9),
}


class FakeEmbedder:
    """Vectors from VECTORS (any other text is far from everything); records
    what it was sent."""

    model = "fake-embedding"

    def __init__(self, *, fail=False):
        self.calls: list[tuple[str, list[str]]] = []
        self.fail = fail
        # Seconds an uraian takes, as a slow Gemini would.
        self.pause = 0.0

    async def embed(self, texts, task):
        self.calls.append((task, list(texts)))
        if task == "DOCUMENT":
            await asyncio.sleep(self.pause)
        if self.fail:
            raise EmbeddingFailed("PROVIDER_UNAVAILABLE")
        return [VECTORS.get(text, [0.0, 0.0, 1.0]) for text in texts]

    def sent(self, task):
        return sorted(text for t, texts in self.calls if t == task for text in texts)


def sheet(*rows):
    found = copy.deepcopy(HISTORICAL_SHEET)
    found["rows"] = [found["rows"][0], *rows]
    return found


# Satuan `bh`, the Kelompok of HISTORICAL_SHEET; each Gate valve 6 inci twice.
VALVES = sheet(
    item("1", 11, DIAMETER, "bh", "1000", "100"),
    item("2", 12, DIAMETER, "bh", "1000", "100"),
    item("3", 13, ANSI, "bh", "2000", "200"),
    item("4", 14, ANSI, "bh", "2000", "200"),
    item("5", 15, EIGHT, "bh", "5000", None),
    item("6", 16, TEE, "bh", "300", None),
    item("7", 17, "Katup kuningan 6 inci", "bh", "1500", "150"),
    # Another Satuan Standar: never an Acuan Mirip of `bh`.
    item("8", 18, DIAMETER, "m", "1", "1"),
)


def settings(tmp_path, **values):
    return Settings(  # pyright: ignore[reportCallIssue]
        _env_file=None, upload_root=tmp_path / "runtime", **values
    )


@pytest.fixture
def embedder():
    return FakeEmbedder()


@pytest.fixture
def first(database, tmp_path, session_for, embedder):
    application = create_app(
        settings(tmp_path, extraction_external_allowed=True),
        database=database,
        text_embedder=embedder,
    )
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client, name="Dewi Evaluator")
        publish_sheet(client, VALVES, marker="katup", filename="OE-Katup.xlsx")
        yield client


def estimate(client, description, unit="bh", quantity="1", **extra):
    response = client.post(
        "/api/bank/estimate",
        json={"description": description, "unit": unit, "quantity": quantity, **extra},
    )
    assert response.status_code == 200, response.text
    return response.json()


def described(references):
    return [(r["description"], r["unit"], r["similar"]) for r in references]


def test_acuan_mirip_are_offered_when_words_find_nothing(first):
    found = estimate(first, SEARCHED)
    assert found["references"] == []
    assert found["unit_price"] is None
    assert found["similar_unavailable"] is False
    # 8 inci passed over; two uraian of two references each make four.
    assert described(found["similar_candidates"]) == [
        (DIAMETER, "bh", True),
        (DIAMETER, "bh", True),
        (ANSI, "bh", True),
        (ANSI, "bh", True),
    ]


def test_using_acuan_mirip_prices_them_as_references(first):
    found = estimate(first, SEARCHED, quantity="2", use_similar=True)
    assert described(found["references"]) == [
        (DIAMETER, "bh", True),
        (DIAMETER, "bh", True),
        (ANSI, "bh", True),
        (ANSI, "bh", True),
    ]
    assert found["similar_candidates"] == []
    # Material 1000, 1000, 2000, 2000; Jasa 100, 100, 200, 200.
    assert (found["material_unit_price"], found["services_unit_price"]) == (
        "1500",
        "150",
    )
    assert (found["unit_price"], found["total"]) == ("1650", "3300")


def test_with_one_reference_found_by_words_its_price_comes_first(first):
    found = estimate(first, BRASS)
    assert described(found["references"]) == [("Katup kuningan 6 inci", "bh", False)]
    assert found["unit_price"] == "1650"
    # One by words and one uraian of two make three.
    assert described(found["similar_candidates"]) == [
        (DIAMETER, "bh", True),
        (DIAMETER, "bh", True),
    ]

    used = estimate(first, BRASS, use_similar=True)
    assert described(used["references"]) == [
        ("Katup kuningan 6 inci", "bh", False),
        (DIAMETER, "bh", True),
        (DIAMETER, "bh", True),
    ]
    # Material 1500, 1000, 1000; Jasa 150, 100, 100.
    assert used["unit_price"] == "1100"
    assert used["similar_candidates"] == []


def test_three_references_found_by_words_never_ask_the_embedder(first, embedder):
    found = estimate(first, "gate valve", use_similar=True)
    assert len(found["references"]) == 5
    assert not any(r["similar"] for r in found["references"])
    assert (found["similar_candidates"], found["similar_unavailable"]) == ([], False)
    assert embedder.calls == []


def test_the_same_texts_are_never_sent_twice(first, embedder):
    estimate(first, SEARCHED)
    # Each uraian of `bh` once, though four of them hold two references.
    assert embedder.sent("QUERY") == [SEARCHED]
    assert embedder.sent("DOCUMENT") == sorted(
        [DIAMETER, ANSI, EIGHT, TEE, "Katup kuningan 6 inci"]
    )

    estimate(first, SEARCHED, use_similar=True)
    estimate(first, BRASS)
    # Only the new search was sent.
    assert embedder.sent("QUERY") == sorted([SEARCHED, BRASS])
    assert len(embedder.calls) == 3


def test_a_failed_search_by_meaning_leaves_the_price_from_words(
    database, tmp_path, session_for, caplog
):
    application = create_app(
        settings(tmp_path, extraction_external_allowed=True),
        database=database,
        text_embedder=FakeEmbedder(fail=True),
    )
    caplog.set_level(logging.INFO)
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client)
        publish_sheet(client, VALVES, marker="katup", filename="OE-Katup.xlsx")
        found = estimate(client, BRASS, use_similar=True)
    assert described(found["references"]) == [("Katup kuningan 6 inci", "bh", False)]
    assert found["unit_price"] == "1650"
    assert (found["similar_candidates"], found["similar_unavailable"]) == ([], True)
    assert "SIMILAR_SEARCH_FAILED code=PROVIDER_UNAVAILABLE" in caplog.text
    assert "kuningan" not in caplog.text.lower()
    assert "gate valve" not in caplog.text.lower()


@pytest.mark.parametrize(
    "values",
    [
        # DEC-028 withdrawn: no external AI, whatever the embedder.
        {"extraction_external_allowed": False},
        # Allowed, but no Gemini key and no embedder given.
        {"extraction_external_allowed": True},
    ],
)
def test_without_permission_or_key_there_is_no_search_by_meaning(
    database, tmp_path, session_for, values, monkeypatch
):
    # A key in the shell must never reach this test: it would call Gemini.
    monkeypatch.delenv("PRISM_GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    embedder = FakeEmbedder()
    given = embedder if not values["extraction_external_allowed"] else None
    application = create_app(
        settings(tmp_path, **values), database=database, text_embedder=given
    )
    with TestClient(application, base_url=HTTPS) as client:
        session_for(client)
        publish_sheet(client, VALVES, marker="katup", filename="OE-Katup.xlsx")
        found = estimate(client, SEARCHED, use_similar=True)
    assert found["references"] == []
    assert (found["similar_candidates"], found["similar_unavailable"]) == ([], False)
    assert embedder.calls == []


def test_references_of_an_oe_pengadaan_are_acuan_mirip_too(first, embedder):
    procurement = first.post("/api/procurements", json=PROCUREMENT).json()
    oe_sheet = copy.deepcopy(SHEET)
    oe_sheet["rows"][1]["description"] = FLANGED
    oe_sheet["rows"][1]["unit"]["value"] = "bh"
    oe = upload_oe(first, procurement["id"], sheet=oe_sheet).json()
    fix = {"row_id": "RAB:r12", "field": "material", "value": "300000"}
    assert confirm_oe(first, oe, 1, [fix]).status_code == 200

    found = estimate(first, SEARCHED)
    candidates = found["similar_candidates"]
    assert [(r["source"], r["description"]) for r in candidates] == [
        ("PROCUREMENT_OE", FLANGED),
        ("HISTORICAL_OE", DIAMETER),
        ("HISTORICAL_OE", DIAMETER),
    ]
    assert candidates[0]["id"] == f"{oe['id']}:1"


def test_two_searches_at_once_send_each_uraian_once(first, embedder):
    """OE Workspace asks a few estimates at once: an uraian another request is
    sending is waited for, not sent again."""
    embedder.pause = 0.5
    together = threading.Barrier(2)

    def ask(description):
        together.wait()
        return estimate(first, description)

    with ThreadPoolExecutor(2) as pool:
        one, two = pool.map(ask, [SEARCHED, BRASS])
    assert len(one["similar_candidates"]) == 4
    assert len(two["similar_candidates"]) == 2
    assert embedder.sent("QUERY") == sorted([SEARCHED, BRASS])
    assert embedder.sent("DOCUMENT") == sorted(
        [DIAMETER, ANSI, EIGHT, TEE, "Katup kuningan 6 inci"]
    )
