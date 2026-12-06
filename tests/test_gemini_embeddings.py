"""Gemini embeddings for Acuan Mirip, with a fake HTTP transport: nothing leaves
the machine. Covers what is sent (address, key, task, dimensions, at most 100
texts a call, the texts and nothing else) and how failures come back. Every
text here is invented."""

import asyncio
import json
import logging

import httpx
import pytest

from app.modules.bank_data_oe.application.similar import EmbeddingFailed
from app.modules.bank_data_oe.infrastructure.embeddings import GeminiTextEmbedder
from app.modules.extraction.providers.gemini import GeminiProvider

KEY = "synthetic-gemini-key-0123456789"
MODEL = "gemini-embedding-001"
URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "gemini-embedding-001:batchEmbedContents"
)


def reply(count, dimensions=768, first=0):
    """Gemini's answer, indented as it sends it: vector n starts with n."""
    return httpx.Response(
        200,
        text=json.dumps(
            {
                "embeddings": [
                    {"values": [float(first + n)] + [0.0123456789] * (dimensions - 1)}
                    for n in range(count)
                ]
            },
            indent=2,
        ),
    )


class FakeGemini:
    """Answers each call with one vector per text sent, numbered across calls."""

    def __init__(self, *answers):
        self.requests: list[httpx.Request] = []
        self.answers = list(answers)
        self.sent = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.answers:
            return self.answers.pop(0)
        count = len(json.loads(request.content)["requests"])
        self.sent += count
        return reply(count, first=self.sent - count)

    def bodies(self):
        return [json.loads(r.content) for r in self.requests]


async def no_pause(_seconds):
    return None


def embedder(gemini, key=KEY):
    return GeminiTextEmbedder(
        GeminiProvider(
            key, MODEL, transport=httpx.MockTransport(gemini), sleep=no_pause
        )
    )


def embed(gemini, texts, task, key=KEY):
    return asyncio.run(embedder(gemini, key).embed(texts, task))


def test_uraian_are_sent_as_documents_with_the_key_in_a_header():
    gemini = FakeGemini()
    vectors = embed(
        gemini, ["Pipa PVC diameter 4 inci", "Gate valve 6 inci"], "DOCUMENT"
    )

    [request] = gemini.requests
    assert (request.method, str(request.url)) == ("POST", URL)
    assert request.headers["x-goog-api-key"] == KEY
    assert KEY not in str(request.url)
    # Only the texts: no price, volume, Pengadaan or Fungsi.
    assert gemini.bodies() == [
        {
            "requests": [
                {
                    "model": "models/gemini-embedding-001",
                    "content": {"parts": [{"text": text}]},
                    "taskType": "RETRIEVAL_DOCUMENT",
                    "outputDimensionality": 768,
                }
                for text in ["Pipa PVC diameter 4 inci", "Gate valve 6 inci"]
            ]
        }
    ]
    assert [len(v) for v in vectors] == [768, 768]
    assert [v[0] for v in vectors] == [0.0, 1.0]


def test_what_is_searched_is_sent_as_a_query():
    gemini = FakeGemini()
    embed(gemini, ["katup gerbang 6 inci"], "QUERY")
    [body] = gemini.bodies()
    assert [r["taskType"] for r in body["requests"]] == ["RETRIEVAL_QUERY"]


def test_at_most_100_texts_go_in_one_call_and_vectors_keep_their_order():
    gemini = FakeGemini()
    texts = [f"Uraian sintetis {n}" for n in range(250)]
    vectors = embed(gemini, texts, "DOCUMENT")
    assert [len(b["requests"]) for b in gemini.bodies()] == [100, 100, 50]
    sent = [
        r["content"]["parts"][0]["text"] for b in gemini.bodies() for r in b["requests"]
    ]
    assert sent == texts
    assert [v[0] for v in vectors] == [float(n) for n in range(250)]


@pytest.mark.parametrize(
    "answer",
    [
        reply(1, dimensions=3072),
        reply(2),
        httpx.Response(200, json={"embeddings": [{"values": ["0.1"] * 768}]}),
        # json.dumps writes NaN, which json.loads reads back.
        httpx.Response(
            200, text=json.dumps({"embeddings": [{"values": [float("nan")] * 768}]})
        ),
        httpx.Response(200, text="not json"),
    ],
)
def test_an_answer_of_the_wrong_shape_is_a_failure(answer):
    with pytest.raises(EmbeddingFailed) as failed:
        embed(FakeGemini(answer), ["Gate valve 6 inci"], "DOCUMENT")
    assert failed.value.code == "INVALID_EMBEDDING"


def test_a_temporary_failure_is_tried_again_then_given_up_without_the_key_in_logs(
    caplog,
):
    caplog.set_level(logging.DEBUG)
    gemini = FakeGemini(*(httpx.Response(503) for _ in range(3)))
    with pytest.raises(EmbeddingFailed) as failed:
        embed(gemini, ["Gate valve 6 inci"], "DOCUMENT")
    assert failed.value.code == "PROVIDER_UNAVAILABLE"
    assert len(gemini.requests) == 3
    assert KEY not in caplog.text
    assert "Gate valve" not in caplog.text


def test_a_refused_request_is_not_tried_again():
    gemini = FakeGemini(httpx.Response(400))
    with pytest.raises(EmbeddingFailed) as failed:
        embed(gemini, ["Gate valve 6 inci"], "DOCUMENT")
    assert failed.value.code == "PROVIDER_REJECTED"
    assert len(gemini.requests) == 1


def test_without_a_key_nothing_is_sent():
    gemini = FakeGemini()
    with pytest.raises(EmbeddingFailed) as failed:
        embed(gemini, ["Gate valve 6 inci"], "DOCUMENT", key="")
    assert failed.value.code == "PROVIDER_NOT_CONFIGURED"
    assert gemini.requests == []
