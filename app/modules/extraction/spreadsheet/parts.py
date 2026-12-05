"""Asking the AI about a workbook: in one request, or a long sheet in parts.

A sheet with more than `part_rows` rows that hold something is cut into as few
even parts as hold at most `part_rows` each. The first request shows every
sheet, a cut sheet its first part only (`render`, `more_rows`); when the sheets
would still show more than twice `part_rows` rows together, as a workbook of
many detail sheets does, each shows at most an even share of that, and the rest
of each follows in parts. Its answer
gives the structure as for any workbook: the document kind, the tables with
their headings and column roles, and the lines of the rows shown. The other
parts of each table on a cut sheet are then asked for all at once, so the
client's cap on requests in flight is the only queue (`render_part`). A part
carries the table's headings and column roles as the first answer gave them,
the first answered row of each kind and level as examples, and the rows right
above it; it answers its own rows.

The lines of every request are joined, in sheet order, into one answer of the
same shape as an answer in one request. A line names its level, not its
parent, so a row may hang under a Kelompok Pekerjaan read in an earlier part.
A line about a row another request shows is left to that request.

When a workbook is read in parts, a request the AI fails, or whose answer
cannot be used, is sent once more; one the service refused, or one that failed
in PRISM itself, is not. When it fails again the reading fails with its
reason, once the other parts have ended: their answers are paid for either way.
A workbook read in one request is not sent again here: that is the Evaluator's
Coba lagi. The tokens of every request, failed ones included, are added up
(`Tally`).
"""

import asyncio
import math
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any, cast

from app.core.config import SPREADSHEET_PART_ROWS
from app.modules.price_deviation.infrastructure.xlsx_parser import WorkbookSheet

from ..contracts import ExtractionFailed
from ..structured import StructuredClient, StructuredRequest, Usage
from .answer import BrokenAnswer, Line, read_lines
from .request import (
    ANSWER_SCHEMA,
    INSTRUCTIONS,
    MAX_OUTPUT_TOKENS,
    PART_INSTRUCTIONS,
    PART_SCHEMA,
    render,
    render_part,
    sheet_rows,
)

# Rows that hold something, at most, of one sheet in one request. At about
# seven output tokens a line and 165 a second, a part is answered in seconds.
PART_ROWS = SPREADSHEET_PART_ROWS
# The first request shows at most this many times `part_rows` rows together.
FIRST_REQUEST_PARTS = 2
# Rows above a part that go out with it.
ABOVE_ROWS = 10
# The service refused the request: a second try would be refused too.
REFUSED = frozenset({"PROVIDER_REJECTED", "PROVIDER_NOT_CONFIGURED"})


class NotAnswered(Exception):
    """No usable answer. `reason` is the client's failure code or the check its
    answer failed, as logged; never content."""

    def __init__(self, reason: str, earlier: tuple[str, ...] = ()):
        super().__init__(reason)
        self.reason = reason
        # The reasons of the tries before the last, oldest first.
        self.earlier = earlier


class Tally:
    """The tokens of every request of one reading."""

    def __init__(self) -> None:
        self._usages: list[Usage] = []

    def add(self, usage: Usage | None) -> None:
        if usage is not None:
            self._usages.append(usage)

    @property
    def usage(self) -> Usage | None:
        """The sum of the counts the replies report; a count none of them
        reports stays None. None before any reply."""
        if not self._usages:
            return None

        def total(name: str) -> int | None:
            counts = [n for u in self._usages if (n := getattr(u, name)) is not None]
            return sum(counts) if counts else None

        return Usage(
            self._usages[0].model,
            total("input_tokens"),
            total("output_tokens"),
            total("thinking_tokens"),
        )


def _split(rows: Sequence[int], size: int) -> list[list[int]]:
    """`rows` in as few parts of at most `size` as can be, as even as can be."""
    count = math.ceil(len(rows) / size)
    each = math.ceil(len(rows) / count)
    return [list(rows[i : i + each]) for i in range(0, len(rows), each)]


def _cut(
    sheets: tuple[WorkbookSheet, ...], part_rows: int
) -> dict[str, list[list[int]]]:
    """The parts of every sheet the first request does not show whole, the
    first part included."""
    filled = {sheet.name: list(sheet_rows(sheet)) for sheet in sheets}
    shown = {
        name: len(_split(rows, part_rows)[0]) if rows else 0
        for name, rows in filled.items()
    }
    # The most rows any sheet shows, lowered until they fit together.
    share = max(shown.values(), default=0)
    limit = FIRST_REQUEST_PARTS * part_rows
    while share > 1 and sum(min(n, share) for n in shown.values()) > limit:
        share -= 1
    cut = {}
    for name, rows in filled.items():
        first = min(shown[name], share)
        if first < len(rows):
            cut[name] = [rows[:first], *_split(rows[first:], part_rows)]
    return cut


def _examples(lines: Iterable[Line]) -> dict[int, str]:
    """The first answered row of each kind and level → its line."""
    first: dict[tuple[str, int], Line] = {}
    for line in sorted(lines, key=_row):
        first.setdefault((line.kind, line.level), line)
    return {line.row: line.text for line in sorted(first.values(), key=_row)}


def _row(line: Line) -> int:
    return line.row


def _part_requests(
    filename: str,
    sheet: WorkbookSheet,
    parts: Sequence[Sequence[int]],
    *,
    columns: Any,
    headings: Sequence[int],
    examples: dict[int, str],
) -> list[tuple[Sequence[int], StructuredRequest]]:
    """The parts of a cut sheet's table after the first, each with its
    request."""
    below = max(headings, default=0)
    filled = [r for part in parts for r in part]
    out = []
    for part in parts[1:]:
        start = filled.index(part[0])
        above = [r for r in filled[:start] if r > below and r not in examples]
        content = render_part(
            filename,
            sheet,
            columns=columns,
            headings=headings,
            examples=examples,
            above=above[-ABOVE_ROWS:],
            rows=part,
        )
        out.append(
            (
                part,
                StructuredRequest(
                    PART_INSTRUCTIONS, content, PART_SCHEMA, MAX_OUTPUT_TOKENS
                ),
            )
        )
    return out


def _first_request(
    filename: str, sheets: tuple[WorkbookSheet, ...], part_rows: int
) -> tuple[StructuredRequest, dict[str, list[list[int]]]]:
    """The first request, and the parts of every sheet it cuts."""
    cut = _cut(sheets, part_rows)
    shown = {name: len(parts[0]) for name, parts in cut.items()}
    content = render(filename, sheets, shown)
    request = StructuredRequest(INSTRUCTIONS, content, ANSWER_SCHEMA, MAX_OUTPUT_TOKENS)
    return request, cut


def planned(
    filename: str, sheets: tuple[WorkbookSheet, ...], part_rows: int
) -> list[StructuredRequest]:
    """The requests a reading sends, before any second try, as if every cut
    sheet held a table; its parts lack the headings, columns and examples the
    first answer would give them. Nothing is sent: for estimates."""
    first, cut = _first_request(filename, sheets, part_rows)
    by_name = {sheet.name: sheet for sheet in sheets}
    parts = [
        request
        for name, sheet_parts in cut.items()
        for _, request in _part_requests(
            filename, by_name[name], sheet_parts, columns=[], headings=[], examples={}
        )
    ]
    return [first, *parts]


async def ask(
    client: StructuredClient,
    filename: str,
    sheets: tuple[WorkbookSheet, ...],
    check: Callable[[Any], object],
    *,
    part_rows: int,
    tally: Tally,
    answered: Callable[[], None] = lambda: None,
) -> Any:
    """The answer for the whole workbook, joined from its parts. `check` raises
    `BrokenAnswer` for an answer that cannot be used: a first answer is
    checked with it before any part is asked for, and the joined answer is
    left to the caller. `answered` is told of each request answered. Raises
    `NotAnswered`."""
    first, cut = _first_request(filename, sheets, part_rows)
    if not cut:
        answer = await send(client, first, _as_is, 1, tally)
        answered()
        return answer

    def read_first(data: Any) -> Any:
        for table in _tables_on(data, cut):
            later = {r for part in cut[table["sheet"]][1:] for r in part}
            lines = read_lines(table.get("rows"))
            table["rows"] = joined(line for line in lines if line.row not in later)
        check(data)
        return data

    answer = await send(client, first, read_first, 2, tally)
    answered()
    # Neither an OE nor a Rincian Penawaran: no table to read on, and its
    # tables are not checked.
    if answer["document_kind"] == "NOT_INPUT":
        return answer
    by_name = {sheet.name: sheet for sheet in sheets}
    asked: list[
        tuple[dict[str, Any], StructuredRequest, Callable[[Any], list[Line]]]
    ] = []
    for table in answer["tables"]:
        parts = cut.get(table["sheet"])
        if parts is None:
            continue
        filled = [r for part in parts for r in part]
        for part, request in _part_requests(
            filename,
            by_name[table["sheet"]],
            parts,
            columns=table["columns"],
            headings=table["header_rows"],
            examples=_examples(read_lines(table["rows"])),
        ):
            asked.append((table, request, _part_reader(filled, part)))

    async def part(request: StructuredRequest, read: Callable[[Any], list[Line]]):
        lines = await send(client, request, read, 2, tally)
        answered()
        return lines

    answers = await _together(part(request, read) for _, request, read in asked)
    for (table, _, _), lines in zip(asked, answers, strict=True):
        table["rows"] = joined([*read_lines(table["rows"]), *lines])
    return answer


def _as_is(data: Any) -> Any:
    return data


def _tables_on(data: Any, cut: dict[str, Any]) -> list[dict[str, Any]]:
    """The tables of an unchecked answer that are on a cut sheet; none in an
    answer that is no OE or Rincian Penawaran, whose tables are never read."""
    if not isinstance(data, dict) or data.get("document_kind") == "NOT_INPUT":
        return []
    tables = data.get("tables")
    if not isinstance(tables, list):
        return []
    return [
        table
        for table in tables
        if isinstance(table, dict)
        and isinstance(table.get("sheet"), str)
        and table["sheet"] in cut
    ]


def joined(lines: Iterable[Line]) -> str:
    return "\n".join(line.text for line in lines)


def _part_reader(
    filled: Sequence[int], part: Sequence[int]
) -> Callable[[Any], list[Line]]:
    own = set(part)
    others = set(filled) - own

    def read(data: Any) -> list[Line]:
        if not isinstance(data, dict) or "rows" not in data:
            raise BrokenAnswer("PART")
        lines: dict[int, Line] = {}
        for line in read_lines(data["rows"]):
            if line.row in others:
                continue
            if line.row not in own:
                raise BrokenAnswer("ROW_NOT_IN_SHEET")
            if line.row in lines:
                raise BrokenAnswer("ROW_REPEATED")
            lines[line.row] = line
        return list(lines.values())

    return read


async def send[T](
    client: StructuredClient,
    request: StructuredRequest,
    read: Callable[[Any], T],
    tries: int,
    tally: Tally,
) -> T:
    """`read` of the first usable answer in `tries` requests."""
    reason, cause = "", None
    reasons: list[str] = []
    for _ in range(tries):
        try:
            reply = await client.generate(request)
        except ExtractionFailed as failure:
            tally.add(failure.usage)
            reason, cause = failure.code, failure
            reasons.append(reason)
            if failure.code in REFUSED:
                break
            continue
        except Exception as exc:
            # The exception text may quote the document; name its type only.
            reason = f"PROVIDER_ERROR type={type(exc).__name__}"
            raise NotAnswered(reason, tuple(reasons)) from exc
        tally.add(reply.usage)
        try:
            return read(reply.data)
        except BrokenAnswer as broken:
            reason, cause = broken.failure, broken
            reasons.append(reason)
    raise NotAnswered(reason, tuple(reasons[:-1])) from cause


async def _together[T](calls: Iterable[Awaitable[T]]) -> list[T]:
    """Every call at once. A failure is raised once every call has ended:
    an answer on its way is paid for, so it is not thrown away. Cancelling
    the wait, as the reading's deadline does, cancels every call."""
    results = await asyncio.gather(*calls, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return cast(list[T], results)
