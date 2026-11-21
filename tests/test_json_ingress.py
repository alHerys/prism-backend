"""Budget checks precede JSON decoding/model allocation, even for streamed bodies."""

import asyncio
import sys

import pytest

from app.core.json_ingress import BoundedJSONCommands, JSONLimitError, inspect_json


@pytest.mark.parametrize(
    "content",
    [b'{"x": "[\\"{]"}', b'{"x":"\\u005b\\\\"}', b"[0,true,false,null,-1.2e+3]"],
)
def test_escaped_strings_do_not_affect_depth_or_primitive_count(content):
    inspect_json(content, max_depth=1, max_tokens=32)


def test_depth_and_token_exact_boundaries():
    inspect_json(b"[[0]]", max_depth=2, max_tokens=5)
    with pytest.raises(JSONLimitError) as depth:
        inspect_json(b"[[0]]", max_depth=1)
    assert depth.value.code == "JSON_DEPTH_LIMIT_EXCEEDED"
    with pytest.raises(JSONLimitError) as tokens:
        inspect_json(b"[[0]]", max_tokens=4)
    assert tokens.value.code == "JSON_TOKEN_LIMIT_EXCEEDED"


@pytest.mark.parametrize(
    "make",
    [
        lambda n: b"1" * n,
        lambda n: b"-" + b"1" * (n - 1),
        lambda n: b"1." + b"1" * (n - 2),
        lambda n: b"1e+" + b"1" * (n - 3),
    ],
)
def test_numeric_literal_character_capacity(make):
    inspect_json(make(4300))
    with pytest.raises(JSONLimitError) as error:
        inspect_json(make(4301))
    assert error.value.code == "JSON_NUMBER_CAPACITY_EXCEEDED"


def test_lower_runtime_integer_capacity_is_respected(monkeypatch):
    monkeypatch.setattr(sys, "get_int_max_str_digits", lambda: 640)
    inspect_json(b"1" * 640)
    with pytest.raises(JSONLimitError):
        inspect_json(b"1" * 641)


@pytest.mark.parametrize("declared", [None, b"1", b"99999999"])
def test_actual_stream_cap_before_downstream_and_stop_consumption(declared):
    seen, calls = [], []

    async def downstream(scope, receive, send):
        calls.append(True)

    messages = [
        {"type": "http.request", "body": b"1234", "more_body": True},
        {"type": "http.request", "body": b"56", "more_body": True},
        {"type": "http.request", "body": b"unconsumed", "more_body": False},
    ]

    async def receive():
        return messages.pop(0)

    async def send(message):
        seen.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/price-deviation/procurements/p/sessions",
        "headers": [(b"content-length", declared)] if declared else [],
    }
    asyncio.run(BoundedJSONCommands(downstream, max_bytes=5)(scope, receive, send))
    assert not calls and len(messages) == 1
    assert seen[0]["status"] == 413


def test_scoped_guard_does_not_read_upload_or_empty_extraction():
    for path in (
        "/api/documents/procurements/p",
        "/api/health",
        "/api/hea/procurements/p/documents/d/extract",
    ):
        seen = []

        async def downstream(scope, receive, send, observed=seen):
            observed.append(True)

        async def receive():
            pytest.fail("Out-of-scope body was consumed")

        asyncio.run(
            BoundedJSONCommands(downstream)(
                {"type": "http", "method": "POST", "path": path}, receive, None
            )
        )
        assert seen == [True]


@pytest.mark.parametrize(
    "chunks,accepted",
    [
        ([b'{"text":"\xc3', b'\xa9"}'], True),
        ([b'{"text":"', b'\xff"}'], False),
        ([b'{"text":"\xc3', b'"}'], False),
    ],
)
def test_strict_utf8_validation_handles_split_codepoints(chunks, accepted):
    observed = []
    messages = [
        {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
        for index, chunk in enumerate(chunks)
    ]

    async def receive():
        return messages.pop(0)

    async def downstream(scope, receive, send):
        observed.append((await receive())["body"])

    async def send(message):
        if message["type"] == "http.response.start":
            observed.append(message["status"])

    asyncio.run(
        BoundedJSONCommands(downstream)(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/price-deviation/procurements/p/sessions",
            },
            receive,
            send,
        )
    )
    assert observed == ([b"".join(chunks)] if accepted else [422])
