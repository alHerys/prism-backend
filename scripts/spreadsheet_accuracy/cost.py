"""What a reading costs: token prices, the estimate shown before a run, and the
ledger of what the accuracy runs have paid.

Prices are US$ per one million tokens, as Google lists them for the paid tier;
thinking tokens are paid as output. A price is known until the date Google
said it changes; after that, or for another model, the run needs the price
given by hand, so an estimate is never made from a stale price.
"""

import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from app.modules.extraction.spreadsheet.request import asked
from app.modules.extraction.structured import StructuredRequest, Usage

MILLION = Decimal(1_000_000)
# A JSON workbook of Indonesian text, addresses and digits runs to about three
# characters a token; the estimate rounds up.
CHARACTERS_PER_TOKEN = 3
# The answer: one short line per row a request shows, about 7 tokens as
# `answer_tokens` counts the key's answers, raised to 10 since real replies
# have run up to a third past that count; plus thinking per request, none
# of which was measured at "low" on 30 November 2026.
OUTPUT_PER_ROW = 10
THINKING_ALLOWANCE = 500
# Gemini writes its answer as JSON indented by two spaces, and its tokenizer
# keeps every digit apart. Counted piece by piece this way, 19 of 22 real
# replies of 30 November 2026 (gemini-3.8-flash) came within 6% of the output
# tokens Gemini reported; 3 went about a third past the count.
_PIECE = re.compile(r"[0-9]| ?[A-Za-z]+|\s*[^\sA-Za-z0-9]+|\s+")


@dataclass(frozen=True)
class Price:
    input: Decimal
    output: Decimal


# Checked 28 November 2026 (aistudio.google.com/docs/pricing). Gemini 3.8
# Flash changes price on 1 January 2027; the new price is not known yet.
PRICES: dict[str, tuple[tuple[date, Price], ...]] = {
    "gemini-3.8-flash": (
        (date(2026, 12, 31), Price(Decimal("0.75"), Decimal("3.75"))),
    ),
}


def known_price(model: str, today: date) -> Price | None:
    for until, price in PRICES.get(model, ()):
        if today <= until:
            return price
    return None


def usd(price: Price, input_tokens: int, output_tokens: int) -> Decimal:
    return (input_tokens * price.input + output_tokens * price.output) / MILLION


def paid_tokens(usage: Usage) -> tuple[int, int] | None:
    """Input and output tokens as billed (thinking is output), or None when
    the reply did not report them."""
    if usage.input_tokens is None or usage.output_tokens is None:
        return None
    return usage.input_tokens, usage.output_tokens + (usage.thinking_tokens or 0)


def answered_rows(request: StructuredRequest) -> int:
    """The rows a request asks the AI to answer: every row shown in a first
    request, the own rows of a part."""
    return sum(len(rows) for rows in asked(request.content).rows.values())


def estimate_tokens(request: StructuredRequest) -> tuple[int, int]:
    characters = (
        len(request.instructions)
        + len(json.dumps(request.schema))
        + len(request.content)
    )
    return (
        math.ceil(characters / CHARACTERS_PER_TOKEN),
        OUTPUT_PER_ROW * answered_rows(request) + THINKING_ALLOWANCE,
    )


def answer_tokens(data: Any) -> int:
    """About the output tokens of `data` written as Gemini writes an answer."""
    text = json.dumps(data, ensure_ascii=False, indent=2)
    count = 0
    for piece in _PIECE.finditer(text):
        word = piece.group().strip()
        count += math.ceil(len(word) / 6) if word.isalpha() else 1
    return count


def rupiah(amount_usd: Decimal, kurs: Decimal) -> Decimal:
    return amount_usd * kurs


def shown_rupiah(value: Decimal) -> str:
    """Rp1.234, or Rp3,4 under ten Rupiah."""
    if value == 0:
        return "Rp0"
    if value < 10:
        text = format(value.quantize(Decimal("0.1"), ROUND_HALF_UP), "f")
        return "Rp" + text.replace(".", ",")
    whole = int(value.quantize(Decimal(1), ROUND_HALF_UP))
    return "Rp" + f"{whole:,}".replace(",", ".")


def shown_count(value: int) -> str:
    return f"{value:,}".replace(",", ".")


class Ledger:
    """What the accuracy runs have paid so far, kept in one JSON file so the
    budget holds across runs. Every fresh call is written down at once."""

    def __init__(self, path: Path):
        self.path = path
        if path.exists():
            self._data = json.loads(path.read_text())
        else:
            self._data = {"rupiah": "0", "calls": []}

    @property
    def spent(self) -> Decimal:
        return Decimal(self._data["rupiah"])

    @property
    def overrun(self) -> Decimal:
        """How far real costs have gone past their estimates, at worst: the
        next estimate is raised by it, never lowered."""
        ratios = [
            Decimal(call["rupiah"]) / Decimal(call["estimate"])
            for call in self._data["calls"]
            if Decimal(call.get("estimate", "0")) > 0
        ]
        return max([Decimal(1), *ratios])

    def add(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        amount: Decimal,
        *,
        estimate: Decimal,
        estimated: bool,
    ) -> None:
        self._data["rupiah"] = format(self.spent + amount, "f")
        self._data["calls"].append(
            {
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "rupiah": format(amount, "f"),
                "estimate": format(estimate, "f"),
                # No token counts came back: the estimate was charged.
                "estimated": estimated,
            }
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self._data, indent=1))
        temporary.replace(self.path)
