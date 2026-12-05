"""The spreadsheet reader: one workbook (.xlsx, .xlsm or .xls) of an OE or a
Rincian Penawaran in, its detail tables out as a Draft.

Behind `read`: the file is checked and opened by the deterministic workbook
reader (`read_workbook`: OOXML, or xlrd for .xls; macros never run), its rows
go to the AI (a long sheet in parts, `parts.py`), the answer is checked, and
every figure is taken from the cell the answer points to. The AI answers
structure only (DEC-029). Where checks of a table fail, the AI answers the
rows that failed again, at most twice, and a second answer is used only when
it is better (`repair.py`).

The file itself is not stored. The answer is kept in the `store` by the file's
SHA-256, the model and the reader version (`stored.py`), so the same file is
never read by the AI twice: the answer kept is the one after repair; a kept
answer is checked again and the figures taken again from the file, never
repaired again, and readings of one file at the same time share one
answer. A file read in parts keeps the answer joined from all of them.

Errors are `DocumentError`s:
- SPREADSHEET_READING_DISABLED (503): the server does not allow external AI
  (DEC-021, DEC-028); nothing is opened or sent.
- UNSUPPORTED_DOCUMENT (415: not .xlsx, .xlsm or .xls), DOCUMENT_TOO_LARGE
  (413), and the structural validator's codes (DOCUMENT_UNREADABLE,
  EMPTY_DOCUMENT, ENCRYPTED_DOCUMENT, DOCUMENT_LIMIT_EXCEEDED, ...): the file
  cannot be opened.
- SPREADSHEET_NOT_READ (503), a `SpreadsheetNotRead`: the AI failed after
  its own retries, its answer did not pass the checks, or the reading took
  longer than its deadline (`DEADLINE`). Its `reason` says which, as the log
  does.

Each reading logs its provider, model, tokens (input, output, thinking, of
every request it sent, repairs included) and seconds, the repair rounds sent
with the failed checks before and after them, and on failure a code; a kept answer logs
SPREADSHEET_READ_STORED with its model and reader version. Never a cell, a file
name or the answer.
"""

import asyncio
import hashlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.modules.documents.contracts import DocumentError, DocumentRole
from app.modules.documents.infrastructure.validation import spreadsheet_kind
from app.modules.price_deviation.contracts import WorkbookParseError
from app.modules.price_deviation.infrastructure.workbooks import read_workbook
from app.modules.price_deviation.infrastructure.xlsx_parser import WorkbookSheet

from ..structured import StructuredClient, StructuredRequest, Usage
from .answer import Answer, BrokenAnswer, read_answer
from .parts import PART_ROWS, NotAnswered, Tally, ask, planned
from .repair import planned_repairs, repair
from .request import READER_VERSION
from .stored import ReadingKey, ReadingStore

logger = logging.getLogger("app.extraction.spreadsheet")

NOT_READ = "SPREADSHEET_NOT_READ"
# A rough estimate of a reading, from the requests it plans: each request
# costs a few seconds, and each row it shows a little more; the parts go
# together, as many at a time as Gemini takes (PRISM_GEMINI_CONCURRENCY).
SECONDS_PER_REQUEST = 5
SECONDS_PER_ROW = 0.08
PARTS_AT_ONCE = 4


class SpreadsheetNotRead(DocumentError):
    """SPREADSHEET_NOT_READ. `reason` is why, as logged: the AI's failure
    code, or the check its answer failed. It never carries content."""

    def __init__(self, reason: str):
        super().__init__(NOT_READ, 503)
        self.reason = reason


@dataclass(frozen=True)
class Progress:
    """What a reading is doing, for the Evaluator waiting on it. `step`: OPEN
    (the file is open), STORED (an answer kept earlier is used), READ (`done`
    of the `parts` requests are answered), CHECK (the figures are taken and
    checked, and rows that fail are asked again). `seconds`: a rough estimate
    of the whole reading. Never any content of the file."""

    step: str
    done: int
    parts: int
    seconds: int


def estimate(requests: list[StructuredRequest]) -> int:
    """Seconds a reading of these requests may take, roughly: the first
    request, then the parts a few at a time."""
    rows = [request.content.count('{"row":') for request in requests]
    seconds = SECONDS_PER_REQUEST + SECONDS_PER_ROW * rows[0]
    rest = rows[1:]
    for start in range(0, len(rest), PARTS_AT_ONCE):
        batch = rest[start : start + PARTS_AT_ONCE]
        seconds += SECONDS_PER_REQUEST + SECONDS_PER_ROW * max(batch)
    return round(seconds)


@dataclass(frozen=True)
class SpreadsheetReading:
    # "OE", "VENDOR_BID" or "NOT_INPUT", as the AI judged the file.
    document_kind: str
    # The detail table the reading chose, the review's default; None without one.
    sheet_id: str | None
    # One `Sheet` (spreadsheet_contracts) per detail table, with its warnings.
    sheets: tuple[dict[str, Any], ...]
    usage: Usage


class SpreadsheetReader:
    def __init__(
        self,
        client: StructuredClient,
        *,
        external_allowed: bool,
        max_bytes: int,
        store: ReadingStore | None = None,
        version: int = READER_VERSION,
        asked_with: str = "",
        part_rows: int = PART_ROWS,
        deadline_seconds: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.client = client
        self.external_allowed = external_allowed
        self.max_bytes = max_bytes
        self.store = store
        self.version = version
        # The client's setting besides its model that changes an answer (the
        # thinking level); kept answers are found by both.
        self.asked_with = asked_with
        # Rows of one sheet in one request; a longer sheet is read in parts.
        self.part_rows = part_rows
        # Asking the AI for one file, every part and second try included.
        self.deadline_seconds = deadline_seconds
        self.clock = clock
        # The answer being found or asked for each file, shared by every
        # reading of that file meanwhile.
        self._answering: dict[ReadingKey, asyncio.Future[tuple[Any, Usage]]] = {}

    async def read(
        self,
        content: bytes,
        filename: str,
        expected_role: DocumentRole | None = None,
        progress: Callable[[Progress], None] | None = None,
    ) -> SpreadsheetReading:
        """Reads one workbook. `expected_role` is where the Evaluator put it
        (OE, VENDOR_BID, or None when not known yet); the reading's own
        `document_kind` is judged without it, and its tables are warned when
        the two differ. `progress` hears each step of the reading this call
        starts; one that joins a reading under way hears OPEN only."""
        self._admit(content, filename)
        started = self.clock()
        sheets = await asyncio.to_thread(self._open, content)
        requests = await asyncio.to_thread(planned, filename, sheets, self.part_rows)
        seconds = estimate(requests)

        def tell(step: str, done: int = 0) -> None:
            if progress is not None:
                progress(Progress(step, done, len(requests), seconds))

        tell("OPEN")
        model = self.client.model
        key = ReadingKey(
            hashlib.sha256(content).hexdigest(),
            f"{model}/{self.asked_with}" if self.asked_with else model,
            self.version,
        )
        answering = self._answering.get(key)
        if answering is None:
            answering = asyncio.ensure_future(
                self._answer(key, filename, sheets, started, tell)
            )
            self._answering[key] = answering
        # A request that goes away does not cancel a reading others may need.
        data, usage = await asyncio.shield(answering)
        answer = read_answer(data, sheets, expected_role)
        return SpreadsheetReading(
            document_kind=answer.document_kind,
            sheet_id=answer.tables[0]["id"] if answer.tables else None,
            sheets=answer.tables,
            usage=usage,
        )

    async def _answer(
        self,
        key: ReadingKey,
        filename: str,
        sheets: tuple[WorkbookSheet, ...],
        started: float,
        tell: Callable[[str, int], None],
    ) -> tuple[Any, Usage]:
        """The answer kept for this file, or else the AI's, kept. A kept answer
        costs no tokens; one that no longer passes the checks is asked again."""
        try:
            kept = await self._with_store("find", lambda store: store.find(key))
            if kept is not None and self._passes(kept, sheets):
                logger.info(
                    "SPREADSHEET_READ_STORED provider=%s model=%s "
                    "reader_version=%s seconds=%.2f",
                    self.client.name,
                    key.model,
                    key.reader_version,
                    self.clock() - started,
                )
                tell("STORED", 0)
                return kept, Usage(key.model, 0, 0, 0)
            data, usage = await self._ask(filename, sheets, started, tell)
            await self._with_store("keep", lambda store: store.keep(key, data))
            return data, usage
        finally:
            self._answering.pop(key, None)

    async def _with_store(
        self, step: str, use: Callable[[ReadingStore], Any]
    ) -> Any | None:
        """`use` of the store, in a thread. A store that fails neither stops
        the reading nor loses an answer paid for: it is logged, and the file
        is read as if nothing were kept."""
        store = self.store
        if store is None:
            return None
        try:
            return await asyncio.to_thread(use, store)
        except Exception as exc:
            # The exception text may quote the document; log its type only.
            logger.warning(
                "SPREADSHEET_READING_STORE_FAILED step=%s type=%s",
                step,
                type(exc).__name__,
            )
            return None

    @staticmethod
    def _passes(data: Any, sheets: tuple[WorkbookSheet, ...]) -> bool:
        # Where the file was put changes the warnings only, never whether the
        # answer passes.
        try:
            read_answer(data, sheets, None)
        except BrokenAnswer:
            return False
        return True

    async def _ask(
        self,
        filename: str,
        sheets: tuple[WorkbookSheet, ...],
        started: float,
        tell: Callable[[str, int], None],
    ) -> tuple[Any, Usage]:
        """The AI's answer, joined from its parts, once it passed the checks
        of §22.3, and repaired where the checks of its tables failed."""
        tally = Tally()
        answered = 0

        def one_more() -> None:
            nonlocal answered
            answered += 1
            tell("READ", answered)

        deadline = None
        if self.deadline_seconds is not None:
            deadline = asyncio.get_running_loop().time() + self.deadline_seconds
        try:
            async with asyncio.timeout_at(deadline):
                data = await ask(
                    self.client,
                    filename,
                    sheets,
                    lambda data: read_answer(data, sheets, None),
                    part_rows=self.part_rows,
                    tally=tally,
                    answered=one_more,
                )
        except TimeoutError as exc:
            raise self._failed("DEADLINE", tally.usage, started) from exc
        except NotAnswered as failure:
            raise self._failed(
                failure.reason, tally.usage, started, failure.earlier
            ) from failure

        def check(data: Any) -> Answer:
            return read_answer(data, sheets, None)

        try:
            check(data)
        except BrokenAnswer as broken:
            raise self._failed(broken.failure, tally.usage, started) from broken
        tell("CHECK", answered)
        data, repaired = await repair(
            self.client,
            filename,
            sheets,
            data,
            check,
            part_rows=self.part_rows,
            tally=tally,
            deadline=deadline,
        )
        usage = tally.usage or Usage(self.client.model, None, None, None)
        extra: dict[str, Any] = {}
        if repaired.rounds:
            extra = {
                "repairs": repaired.rounds,
                "failed_checks": f"{repaired.before}>{repaired.after}",
            }
        if unused := check(data).unused:
            extra["left_out"] = ",".join(f"{name}:{n}" for name, n in unused.items())
        self._log("SPREADSHEET_READ", usage, started, **extra)
        return data, usage

    async def requests(self, content: bytes, filename: str) -> list[StructuredRequest]:
        """The requests a reading of this file sends, before any second try,
        as if every sheet too long for one request held a table. Nothing is
        sent or kept: for estimates. Raises the `DocumentError`s of `read`."""
        self._admit(content, filename)
        sheets = await asyncio.to_thread(self._open, content)
        return planned(filename, sheets, self.part_rows)

    async def possible_repairs(
        self, content: bytes, filename: str
    ) -> list[StructuredRequest]:
        """The most a reading of this file may send for repair rounds, as if
        every sheet held a table whose every row failed. Nothing is sent: for
        estimates. Raises the `DocumentError`s of `read`."""
        self._admit(content, filename)
        sheets = await asyncio.to_thread(self._open, content)
        return planned_repairs(filename, sheets, self.part_rows)

    def _admit(self, content: bytes, filename: str) -> None:
        if not self.external_allowed:
            raise DocumentError("SPREADSHEET_READING_DISABLED", 503)
        spreadsheet_kind(filename)
        if len(content) > self.max_bytes:
            raise DocumentError("DOCUMENT_TOO_LARGE", 413)

    def _open(self, content: bytes) -> tuple[WorkbookSheet, ...]:
        try:
            return read_workbook(content)
        except WorkbookParseError as exc:
            code = (
                "DOCUMENT_LIMIT_EXCEEDED"
                if exc.code == "TECHNICAL_CAPACITY_EXCEEDED"
                else "DOCUMENT_UNREADABLE"
            )
            raise DocumentError(code) from exc

    def _failed(
        self,
        reason: str,
        usage: Usage | None,
        started: float,
        earlier: tuple[str, ...] = (),
    ) -> SpreadsheetNotRead:
        extra = {}
        if earlier:
            # One word each: `INVALID_ANSWER reason=HEADER_ROW` as
            # `INVALID_ANSWER:HEADER_ROW`.
            extra["earlier"] = ",".join(
                r.replace(" reason=", ":").replace(" ", ":") for r in earlier
            )
        self._log("SPREADSHEET_READ_FAILED", usage, started, **extra, code=reason)
        return SpreadsheetNotRead(reason)

    def _log(self, event: str, usage: Usage | None, started: float, **extra) -> None:
        def count(value: int | None) -> str:
            return "-" if value is None else str(value)

        logger.info(
            "%s provider=%s model=%s input_tokens=%s output_tokens=%s "
            "thinking_tokens=%s seconds=%.2f%s",
            event,
            self.client.name,
            usage.model if usage is not None else self.client.model,
            count(usage.input_tokens if usage else None),
            count(usage.output_tokens if usage else None),
            count(usage.thinking_tokens if usage else None),
            self.clock() - started,
            "".join(f" {key}={value}" for key, value in extra.items()),
        )
