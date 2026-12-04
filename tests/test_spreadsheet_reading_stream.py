# ruff: noqa: F811  (the fixtures imported from test_spreadsheet_reading)
"""The reading as a stream of news (`POST /api/spreadsheet-readings/stream`):
what the server is doing and how long it should take, then the reading itself.

Every workbook is built here with invented figures; a fake AI answers its
structure. Nothing here reaches Gemini.
"""

import json

from app.modules.extraction.contracts import ExtractionFailed
from tests.stored_files import name_file
from tests.test_spreadsheet_reading import (  # noqa: F401  (fixtures)
    ANSWER,
    FIFTY_MIB,
    LONG,
    LONG_LINES,
    RAB,
    RAB_BOOK,
    by_rows,
    linked_workbook,
    read,
    start,
    workbook,
)


def stream(client, content: bytes, *, filename="OE Fiktif.xlsx", role="OE", body=None):
    """As the frontend reads it: the workbook stored in parts, then named; or
    the refusal of the stored upload."""
    if body is None:
        named = name_file(client, content, filename=filename)
        if not isinstance(named, dict):
            return named
        body = {"filename": filename, "stored_file": named, "role": role}
    return client.post("/api/spreadsheet-readings/stream", json=body)


def events(response) -> list[tuple[str, dict]]:
    """(event, data) of each message, the keepalive comments left out."""
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    out = []
    for block in response.text.split("\n\n"):
        fields = dict(
            line.split(": ", 1)
            for line in block.splitlines()
            if not line.startswith(":")
        )
        if fields:
            out.append((fields["event"], json.loads(fields["data"])))
    return out


def steps(news: list[tuple[str, dict]]) -> list[tuple[str, int, int]]:
    return [
        (data["step"], data["done"], data["parts"])
        for event, data in news
        if event == "progress"
    ]


def test_a_file_read_in_one_request_tells_each_step_then_gives_the_reading(start):
    client, ai = start(ANSWER)

    news = events(stream(client, workbook(RAB)))

    assert steps(news) == [("OPEN", 0, 1), ("READ", 1, 1), ("CHECK", 1, 1)]
    assert news[0][1]["seconds"] > 0
    (event, reading) = news[-1]
    assert event == "result"
    # The same reading as the plain request gives; that one is kept, not asked.
    assert reading == read(client, workbook(RAB)).json()
    assert len(ai.requests) == 1


def test_a_long_sheet_counts_its_parts_and_takes_longer(start):
    client, ai = start(by_rows(LONG_LINES), spreadsheet_part_rows=4)
    short, _ = start(ANSWER)

    news = events(stream(client, workbook(LONG)))

    sent = len(ai.requests)
    assert sent > 1
    assert steps(news)[0] == ("OPEN", 0, sent)
    assert [done for step, done, _ in steps(news) if step == "READ"] == list(
        range(1, sent + 1)
    )
    assert news[-1][0] == "result"
    assert news[0][1]["seconds"] > events(stream(short, workbook(RAB)))[0][1]["seconds"]


def test_a_kept_reading_says_so_and_asks_nothing(start):
    client, ai = start(ANSWER)
    read(client, workbook(RAB))

    news = events(stream(client, workbook(RAB)))

    assert steps(news) == [("OPEN", 0, 1), ("STORED", 0, 1)]
    assert news[-1][0] == "result"
    assert len(ai.requests) == 1


def test_a_reading_that_fails_ends_with_its_error(start):
    failing, _ = start(failure=ExtractionFailed("PROVIDER_UNAVAILABLE"))
    off, _ = start(ANSWER, allowed=False)

    failed = events(stream(failing, workbook(RAB)))
    disabled = events(stream(off, workbook(RAB)))
    broken = events(stream(off, b"", body={"filename": "OE.xlsx"}))

    assert failed[-1] == ("error", {"status": 503, "code": "SPREADSHEET_NOT_READ"})
    assert disabled == [
        ("error", {"status": 503, "code": "SPREADSHEET_READING_DISABLED"})
    ]
    assert broken == [("error", {"status": 422, "code": "INVALID_READING_REQUEST"})]


def test_the_stream_needs_a_signed_in_akun(start):
    client, ai = start(ANSWER, signed_in=False)

    response = stream(client, workbook(RAB))

    assert response.status_code == 401
    assert ai.requests == []


def test_a_file_over_50_mib_is_refused_before_any_stream(start):
    client, ai = start(ANSWER)

    # Refused when its stored upload is announced: nothing is sent to read.
    response = stream(client, linked_workbook(RAB_BOOK, FIFTY_MIB + 1))

    assert (response.status_code, response.json()["error"]["code"]) == (
        413,
        "DOCUMENT_TOO_LARGE",
    )
    assert ai.requests == []


def test_the_stream_declares_only_its_size_refusal_as_json(start):
    client, _ = start(ANSWER)

    operation = client.app.openapi()["paths"]["/api/spreadsheet-readings/stream"][
        "post"
    ]

    # Every other failure is an `error` event inside the stream (§22.9).
    refusals = {code for code in operation["responses"] if code.startswith("4")}
    assert refusals == {"413"}
    assert operation["responses"]["413"]["content"]["application/json"]["schema"][
        "$ref"
    ].endswith("/ErrorResponse")
