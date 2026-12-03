"""The AI replies kept on the laptop, and the client that pays for new ones
only within the budget.

A reply is kept under the SHA-256 of everything that shapes it (the reader's
version, which changes with the answer's format, model, thinking level,
instructions, schema, content and output limit), so the same workbook read the
same way never goes out twice, and a reply of another format is never used.
Replies hold structure and cell addresses only, never a figure; they stay in
the accuracy folder, outside every repository.
"""

import asyncio
import hashlib
import json
import time
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.modules.extraction.contracts import ExtractionFailed
from app.modules.extraction.spreadsheet.parts import REFUSED
from app.modules.extraction.spreadsheet.request import READER_VERSION
from app.modules.extraction.structured import (
    StructuredClient,
    StructuredReply,
    StructuredRequest,
    Usage,
)

from .cost import Ledger, Price, estimate_tokens, paid_tokens, rupiah, usd

# Failures that say the same next time: kept like a reply.
LASTING_FAILURES = frozenset({"INVALID_EXTRACTION"})
# Failures where the service refused the request before reading it (REFUSED):
# nothing is charged, and the run stops (a wrong key or model fails every file).
# Kept replies only: a request without one is not sent.
NOT_KEPT = "NOT_KEPT"
NOT_SENT = REFUSED | {"EXTRACTION_CAPACITY_BUSY", NOT_KEPT}


@dataclass(frozen=True)
class Kept:
    data: Any
    model: str
    input_tokens: int | None
    output_tokens: int | None
    thinking_tokens: int | None
    seconds: float
    # A lasting failure code instead of an answer.
    failure: str | None = None

    @property
    def usage(self) -> Usage:
        return Usage(
            self.model, self.input_tokens, self.output_tokens, self.thinking_tokens
        )


class Replies:
    def __init__(self, folder: Path):
        self.folder = folder

    @staticmethod
    def key(model: str, thinking_level: str, request: StructuredRequest) -> str:
        shape = json.dumps(
            {
                "reader_version": READER_VERSION,
                "model": model,
                "thinking_level": thinking_level,
                "instructions": request.instructions,
                "schema": request.schema,
                "content": request.content,
                "max_output_tokens": request.max_output_tokens,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(shape.encode()).hexdigest()

    def _path(self, key: str) -> Path:
        return self.folder / f"{key}.json"

    def get(self, key: str) -> Kept | None:
        path = self._path(key)
        if not path.exists():
            return None
        return Kept(**json.loads(path.read_text()))

    def put(self, key: str, kept: Kept) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        temporary = self._path(key).with_suffix(".tmp")
        temporary.write_text(json.dumps(asdict(kept), ensure_ascii=False))
        temporary.replace(self._path(key))


@dataclass(frozen=True)
class Call:
    """One request of a reading: kept, or sent and paid for."""

    kept: bool
    usage: Usage | None
    seconds: float
    # What the tokens cost, kept or not.
    rupiah: Decimal
    # What this run paid for it.
    paid: Decimal
    failure: str | None = None


class BudgetReached(Exception):
    pass


class MeteredClient:
    """A `StructuredClient` that answers from the kept replies when it can,
    and otherwise sends the request only when the ledger, plus the estimates
    of this request and of those still in flight, stays within the budget:
    the parts of a long sheet go out together, before any is paid for.

    The same request asked again in one reading, as a part sent once more,
    is kept under a key of its own (`new_reading` starts the count), so a
    rerun replays every try in turn."""

    def __init__(
        self,
        inner: StructuredClient,
        replies: Replies,
        ledger: Ledger,
        *,
        thinking_level: str,
        price: Price | None,
        kurs: Decimal,
        budget: Decimal,
    ):
        self.inner = inner
        self.name = inner.name
        self.model = inner.model
        self.replies = replies
        self.ledger = ledger
        self.thinking_level = thinking_level
        self.price = price
        self.kurs = kurs
        self.budget = budget
        self.calls: list[Call] = []
        # Why the run must stop: "BUDGET" or a refusal code.
        self.stopped: str | None = None
        # The raised estimates of the requests sent and not yet paid for.
        self._in_flight = Decimal(0)
        # How often each request was asked in this reading.
        self._asked: dict[str, int] = {}

    def new_reading(self) -> None:
        self.calls = []
        self._asked = {}

    def admit(self, estimate: Decimal) -> bool:
        """Whether a reading estimated at `estimate` still fits the budget,
        raised as every estimate is; when it does not, the run stops. While
        the run goes on, a reading from kept replies alone (estimate 0) fits
        whatever the ledger says."""
        if (
            not self.stopped
            and estimate > 0
            and self.ledger.spent + estimate * self.ledger.overrun > self.budget
        ):
            self.stopped = "BUDGET"
        return not self.stopped

    def cost(self, usage: Usage | None) -> Decimal | None:
        tokens = paid_tokens(usage) if usage is not None else None
        if tokens is None or self.price is None:
            return None
        return rupiah(usd(self.price, *tokens), self.kurs)

    def estimate(self, request: StructuredRequest) -> Decimal:
        assert self.price is not None
        return rupiah(usd(self.price, *estimate_tokens(request)), self.kurs)

    def key(self, request: StructuredRequest) -> str:
        return Replies.key(self.model, self.thinking_level, request)

    def _charge(self, usage: Usage | None, request: StructuredRequest) -> Decimal:
        """Writes the cost of one sent request down, from the tokens it
        reports, or from the estimate when it reports none."""
        estimate = self.estimate(request)
        cost = self.cost(usage)
        estimated = cost is None
        if cost is None:
            cost = estimate
        tokens = (paid_tokens(usage) if usage is not None else None) or (0, 0)
        self.ledger.add(
            self.model, *tokens, cost, estimate=estimate, estimated=estimated
        )
        return cost

    async def generate(self, request: StructuredRequest) -> StructuredReply:
        key = self.key(request)
        tries = self._asked[key] = self._asked.get(key, 0) + 1
        if tries > 1:
            key = f"{key}-{tries}"
        kept = self.replies.get(key)
        if kept is not None:
            usage = kept.usage
            self.calls.append(
                Call(
                    True,
                    usage,
                    kept.seconds,
                    self.cost(usage) or Decimal(0),
                    Decimal(0),
                    kept.failure,
                )
            )
            if kept.failure is not None:
                raise ExtractionFailed(kept.failure, usage)
            return StructuredReply(data=kept.data, usage=usage)
        # The estimate, raised by how far real readings have gone past theirs.
        if self.price is None:
            self.stopped = "BUDGET"
            raise BudgetReached
        reserved = self.estimate(request) * self.ledger.overrun
        if self.ledger.spent + self._in_flight + reserved > self.budget:
            self.stopped = "BUDGET"
            raise BudgetReached
        self._in_flight += reserved
        try:
            return await self._send(key, request)
        finally:
            self._in_flight -= reserved

    async def _send(self, key: str, request: StructuredRequest) -> StructuredReply:
        started = time.monotonic()
        try:
            reply = await self.inner.generate(request)
        except ExtractionFailed as failure:
            seconds = time.monotonic() - started
            paid = Decimal(0)
            if failure.code not in NOT_SENT:
                paid = self._charge(failure.usage, request)
            if failure.code in REFUSED:
                self.stopped = failure.code
            if failure.code in LASTING_FAILURES:
                self.replies.put(
                    key, self._kept(None, failure.usage, seconds, failure.code)
                )
            self.calls.append(
                Call(False, failure.usage, seconds, paid, paid, failure.code)
            )
            raise
        except (Exception, asyncio.CancelledError) as error:
            # Stopped (another part of the reading failed) or broken on the
            # way: it may have been paid for all the same.
            seconds = time.monotonic() - started
            paid = self._charge(None, request)
            code = "STOPPED" if isinstance(error, asyncio.CancelledError) else None
            self.calls.append(
                Call(False, None, seconds, paid, paid, code or "PROVIDER_ERROR")
            )
            raise
        seconds = time.monotonic() - started
        paid = self._charge(reply.usage, request)
        self.replies.put(key, self._kept(reply.data, reply.usage, seconds, None))
        self.calls.append(Call(False, reply.usage, seconds, paid, paid))
        return reply

    def _kept(
        self, data: Any, usage: Usage | None, seconds: float, failure: str | None
    ) -> Kept:
        return Kept(
            data=data,
            model=self.model,
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            thinking_tokens=usage.thinking_tokens if usage else None,
            seconds=round(seconds, 2),
            failure=failure,
        )
