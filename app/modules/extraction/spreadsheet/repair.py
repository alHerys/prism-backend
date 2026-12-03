"""Repair rounds: when checks of a reading fail, the AI answers the rows that
failed once more, and its second answer is used only when it is better.

Each table with a failed check goes out in a request of its own, all at once
(`render_repair`): its column roles and headings, and the rows that failed,
each with its line and why, with the rows they hang under and, for a total
that failed, the rows it sums; at most `part_rows` of them, never the whole
sheet. The AI answers their lines again, and the column roles of the table.

A table's second answer replaces its lines of those rows, and its column
roles, only when more checks of the reading then pass and none newly fails.
A check passes only where it still applies (`_applies`): the row is still of
a kind the check looks at, and still reads what the check compared. So an
Item Pekerjaan whose Jumlah the file computes wrong keeps its label when it is
answered again as a Keterangan, or with its Harga Satuan column dropped (a
Harga Satuan worked out from the Jumlah is never checked); one answered again
as the subtotal it is passes, its Jumlah then checked against the sum it
stands for. Figures are never answered: they stay as the file prints them. A
hidden row that prints a price is a fact of the file, and no reason to ask
again.

At most `ROUNDS` rounds. A table whose round kept no change is not asked again,
and a reading that passes every check costs no request. A request that fails
twice, or outlasts the reading's deadline, leaves the answer as it was.
"""

import asyncio
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

from app.modules.price_deviation.infrastructure.xlsx_parser import WorkbookSheet

from ..structured import StructuredClient, StructuredRequest
from .answer import Answer, BrokenAnswer, Line, read_lines
from .checks import has_own_volume, subtotals_after_kelompok, table_check
from .parts import NotAnswered, Tally, joined, send
from .request import (
    MAX_OUTPUT_TOKENS,
    REPAIR_INSTRUCTIONS,
    REPAIR_SCHEMA,
    render_repair,
    sheet_rows,
)

ROUNDS = 2
# Tries of one repair request: a second when the AI fails or its answer is
# broken, as for a part.
TRIES = 2

# The figures a row reads (`Sheet` fields), as checks compare them.
_AMOUNTS = ("material", "services", "combined")
_PRICES = ("material", "services")
# Checks of a row's own figures.
_FIGURE_CHECKS = (
    "MATERIAL_AMOUNT",
    "SERVICES_AMOUNT",
    "COMBINED_AMOUNT",
    "VOLUME_MISSING",
    "UNIT_MISSING",
)
_WORK = ("CATEGORY", "ITEM")
_TOTALS = ("SUBTOTAL", "TOTAL")
# Checks of a sum: the rows summed go out with the row.
_SUMS = ("GROUP_TOTAL", "PARENT_TOTAL")


class Failure(NamedTuple):
    """A failed check of a reading."""

    sheet: str
    # The sheet row, or None for a check of the whole table.
    row: int | None
    code: str


@dataclass(frozen=True)
class Repaired:
    # Rounds sent; 0 when every check passed at once.
    rounds: int
    # Failed checks before the first round and after the last.
    before: int
    after: int


def failures(answer: Answer) -> frozenset[Failure]:
    """The checks of `answer` that failed and may come from the reading: every
    row label but a hidden priced row's, every priced row left out, and a
    table's total and summary-sheet warnings. The warnings of where the file
    was put, of Kelompok Harga and of external links are not checks."""
    found: set[Failure] = set()
    for table in answer.tables:
        sheet = table["id"]
        for line in table["rows"]:
            for check in line.get("checks", ()):
                if check["code"] != "HIDDEN_ROW":
                    found.add(Failure(sheet, line["sourceRow"], check["code"]))
        for row in answer.left_out.get(sheet, ()):
            found.add(Failure(sheet, row, "LEFT_OUT"))
        for warning in table["warnings"]:
            if (code := table_check(warning)) is not None:
                found.add(Failure(sheet, None, code))
    return frozenset(found)


def _reads(line: dict[str, Any]) -> set[str]:
    """The figures and Satuan of a row read from a cell; a derived Harga Satuan
    is none."""
    prices = line.get("unitPrice") or {}
    fields = {name: line.get(name) for name in (*_AMOUNTS, "volume", "unit")}
    fields |= {f"unitPrice.{name}": prices.get(name) for name in _PRICES}
    return {
        name
        for name, figure in fields.items()
        if figure is not None
        and figure["state"] == "VALUE"
        and not figure.get("derived")
    }


def _prints_amount(line: dict[str, Any]) -> bool:
    return not _reads(line).isdisjoint(_AMOUNTS)


class _Table:
    """A table as read, for looking up its rows and what hangs under them."""

    def __init__(self, table: dict[str, Any]):
        self.rows = {line["sourceRow"]: line for line in table["rows"]}
        by_id = {line["id"]: line["sourceRow"] for line in table["rows"]}
        self.parent = {
            line["sourceRow"]: by_id.get(line.get("parentId", ""))
            for line in table["rows"]
        }
        self.under: dict[int | None, list[int]] = {}
        for row, parent in self.parent.items():
            self.under.setdefault(parent, []).append(row)
        # A subtotal at the top level → the Kelompok whose work it follows.
        self.kelompok = {
            by_id[found]: group["sourceRow"]
            for found, group in subtotals_after_kelompok(table["rows"]).items()
        }

    def children(self, row: int | None, kinds: Sequence[str]) -> list[int]:
        return [r for r in self.under.get(row, []) if self.rows[r]["kind"] in kinds]

    def ancestors(self, row: int) -> list[int]:
        out = []
        parent = self.parent.get(row)
        while parent is not None:
            out.append(parent)
            parent = self.parent.get(parent)
        return out


def _tables(answer: Answer) -> dict[str, _Table]:
    return {table["id"]: _Table(table) for table in answer.tables}


def _applies(
    before: dict[str, _Table], after: dict[str, _Table], failure: Failure
) -> bool:
    """Whether the reading `after` still checks what failed in `before`: the
    row is still of a kind the check looks at, and still reads what it
    compared. A code it does not know never counts as passed."""
    table = after.get(failure.sheet)
    if table is None:
        return False
    if failure.row is None:
        if failure.code == "TOTAL":
            return any(
                _prints_amount(table.rows[r]) for r in table.children(None, _TOTALS)
            )
        return failure.code == "SUMMARY"
    line = table.rows.get(failure.row)
    if line is None:
        return False
    kind, code = line["kind"], failure.code
    if code in _FIGURE_CHECKS:
        old = before[failure.sheet].rows.get(failure.row)
        compared = _reads(old) if old is not None else set()
        checked = kind in ("ITEM", *_TOTALS) or bool(table.children(failure.row, _WORK))
        return checked and compared <= _reads(line)
    if code == "GROUP_TOTAL":
        totals = table.children(failure.row, _TOTALS)
        return kind in _WORK and any(_prints_amount(table.rows[r]) for r in totals)
    if code == "PARENT_TOTAL":
        # An Item Pekerjaan with its own Volume is not compared with its parts.
        return (
            kind in _WORK
            and _prints_amount(line)
            and not has_own_volume(line)
            and bool(table.children(failure.row, _WORK))
        )
    if code == "TOP_SUBTOTAL":
        # Still a subtotal that reads a Jumlah and is compared: at the top
        # level after a Kelompok's work, or under work it then sums.
        parent = table.parent[failure.row]
        if parent is None:
            parent = table.kelompok.get(failure.row)
        return (
            kind == "SUBTOTAL"
            and _prints_amount(line)
            and parent is not None
            and bool(table.children(parent, _WORK))
        )
    if code == "NUMBER_ORDER":
        # Numbered work or a Keterangan Pekerjaan (a NOTE that has a scope),
        # and every row it hung under is still work: one answered again as a
        # note, or left out, takes away the numbers it is compared with.
        numbered = kind in _WORK or (kind == "NOTE" and line["scope"] != "NONE")
        kept = all(
            r in table.rows and table.rows[r]["kind"] in _WORK
            for r in before[failure.sheet].ancestors(failure.row)
        )
        return numbered and bool(line["number"]) and kept
    if code == "REPEATED_COLUMN":
        # Dropping a role the answer gave a second column by mistake is the
        # fix, and leaves nothing to compare: it passes while the row still
        # reads everything it read before, from the leftmost column.
        old = before[failure.sheet].rows.get(failure.row)
        return old is not None and _reads(old) <= _reads(line)
    if code == "LEFT_OUT":
        return kind in (*_WORK, *_TOTALS) and _prints_amount(line)
    return False


def better(before: Answer, after: Answer) -> bool:
    """More checks pass in `after` and none fails that passed in `before`."""
    old = failures(before)
    tables_before, tables_after = _tables(before), _tables(after)
    still = failures(after) | {
        f for f in old if not _applies(tables_before, tables_after, f)
    }
    return still < old


def _rows_to_ask(
    table: _Table, found: Iterable[Failure], limit: int
) -> dict[int, list[str]]:
    """The rows of a table to ask about (row → the codes of its problems): the
    rows that failed, the rows they hang under, and the rows a failed sum
    sums; at most `limit`, the rows that failed first."""
    problems: dict[int, list[str]] = {}
    summed: list[int] = []
    for failure in sorted(found, key=lambda f: (f.row or 0, f.code)):
        if failure.row is not None:
            problems.setdefault(failure.row, []).append(failure.code)
            if failure.code in _SUMS:
                summed += table.under.get(failure.row, [])
            # A subtotal unlike the Kelompok above it goes out with that
            # Kelompok and its work.
            if failure.code == "TOP_SUBTOTAL" and failure.row in table.kelompok:
                group = table.kelompok[failure.row]
                summed += [group, *table.under.get(group, [])]
            continue
        top = table.children(None, _WORK)
        for final in table.children(None, _TOTALS) or top:
            problems.setdefault(final, []).append(failure.code)
        if failure.code == "TOTAL":
            summed += top
    above = [r for row in problems if row in table.rows for r in table.ancestors(row)]
    picked = list(dict.fromkeys([*sorted(problems), *above, *summed]))[:limit]
    return {row: problems.get(row, []) for row in sorted(picked)}


def _replaced(
    data: Any, sheet: str, sent: set[int], columns: Any, lines: Sequence[Line]
) -> Any:
    """`data` with the table on `sheet` given `columns`, and `lines` in place
    of its lines of the rows `sent`; a row sent and not answered is left out."""
    tables = []
    for table in data["tables"]:
        if table["sheet"] == sheet:
            kept = [line for line in read_lines(table["rows"]) if line.row not in sent]
            table = table | {
                "columns": columns,
                "rows": joined(sorted([*kept, *lines], key=lambda line: line.row)),
            }
        tables.append(table)
    return data | {"tables": tables}


@dataclass(frozen=True)
class _Ask:
    sheet: str
    sent: set[int]
    request: StructuredRequest


def _reply_reader(
    ask: _Ask, data: Any, check: Callable[[Any], Answer]
) -> Callable[[Any], tuple[Any, list[Line]]]:
    """Reads a repair reply into its columns and lines. A reply that makes the
    answer `data` fail a check of §22.3 is broken, so it is asked once more."""

    def read(reply: Any) -> tuple[Any, list[Line]]:
        if not isinstance(reply, dict) or "rows" not in reply or "columns" not in reply:
            raise BrokenAnswer("REPAIR")
        lines: dict[int, Line] = {}
        for line in read_lines(reply["rows"]):
            # A row it was not asked about keeps its line.
            if line.row not in ask.sent:
                continue
            if line.row in lines:
                raise BrokenAnswer("ROW_REPEATED")
            lines[line.row] = line
        answered = list(lines.values())
        check(_replaced(data, ask.sheet, ask.sent, reply["columns"], answered))
        return reply["columns"], answered

    return read


def _request(content: str) -> StructuredRequest:
    return StructuredRequest(
        REPAIR_INSTRUCTIONS, content, REPAIR_SCHEMA, MAX_OUTPUT_TOKENS
    )


def _asks(
    filename: str,
    sheets: dict[str, WorkbookSheet],
    data: Any,
    checked: Answer,
    found: frozenset[Failure],
    wanted: set[str],
    part_rows: int,
) -> list[_Ask]:
    """One request per table on a sheet in `wanted` that has a failed check."""
    tables = _tables(checked)
    asks = []
    for table in data["tables"]:
        sheet = table["sheet"]
        failed = [f for f in found if f.sheet == sheet]
        if sheet not in wanted or not failed:
            continue
        rows = _rows_to_ask(tables[sheet], failed, part_rows)
        answered = {line.row: line.text for line in read_lines(table["rows"])}
        content = render_repair(
            filename,
            sheets[sheet],
            columns=table["columns"],
            headings=table["header_rows"],
            rows={r: (answered.get(r), codes) for r, codes in rows.items()},
        )
        asks.append(_Ask(sheet, set(rows), _request(content)))
    return asks


async def repair(
    client: StructuredClient,
    filename: str,
    sheets: tuple[WorkbookSheet, ...],
    data: Any,
    check: Callable[[Any], Answer],
    *,
    part_rows: int,
    tally: Tally,
    deadline: float | None,
) -> tuple[Any, Repaired]:
    """The best answer within `ROUNDS` repair rounds. `data` is an answer that
    `check` (which raises `BrokenAnswer`) passed; `deadline` is on the event
    loop's clock."""
    by_name = {sheet.name: sheet for sheet in sheets}
    best, checked = data, check(data)
    before = len(failures(checked))
    # The tables a round may ask about: those whose last round kept a change.
    wanted = {table["sheet"] for table in data["tables"]}
    rounds = 0
    while rounds < ROUNDS and (found := failures(checked)):
        asks = _asks(filename, by_name, best, checked, found, wanted, part_rows)
        if not asks:
            break
        rounds += 1
        try:
            async with asyncio.timeout_at(deadline):
                replies = await asyncio.gather(
                    *(
                        send(
                            client,
                            ask.request,
                            _reply_reader(ask, best, check),
                            TRIES,
                            tally,
                        )
                        for ask in asks
                    ),
                    return_exceptions=True,
                )
        except TimeoutError:
            break
        wanted = set()
        for ask, reply in zip(asks, replies, strict=True):
            if isinstance(reply, NotAnswered):
                continue
            if isinstance(reply, BaseException):
                raise reply
            # Tried on the best answer so far, which another table's change
            # of this round may have made.
            candidate = _replaced(best, ask.sheet, ask.sent, *reply)
            try:
                read_again = check(candidate)
            except BrokenAnswer:
                continue
            if better(checked, read_again):
                best, checked = candidate, read_again
                wanted.add(ask.sheet)
    return best, Repaired(rounds, before, len(failures(checked)))


def planned_repairs(
    filename: str, sheets: tuple[WorkbookSheet, ...], part_rows: int
) -> list[StructuredRequest]:
    """About the most the rounds of a reading may send, as if every sheet held
    a table whose every row failed: `part_rows` rows of each sheet, each with
    a line and a problem, in every one of `ROUNDS` rounds. Nothing is sent:
    for estimates."""
    one_round = []
    for sheet in sheets:
        rows = list(sheet_rows(sheet))[:part_rows]
        if not rows:
            continue
        content = render_repair(
            filename,
            sheet,
            columns=[],
            headings=[],
            rows={r: (f"{r} I1", ["MATERIAL_AMOUNT"]) for r in rows},
        )
        one_round.append(_request(content))
    return one_round * ROUNDS
