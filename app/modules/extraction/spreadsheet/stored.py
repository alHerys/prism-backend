"""Where the reader keeps the AI's answers, so that a file is read once.

A kept answer is found again by the file's SHA-256, the model asked and the
reader version (`request.READER_VERSION`); changing either reads the file
again. The answer holds structure and cell addresses only; the tables are read
again from the file with it. Methods block; the reader calls them in a thread.
"""

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class ReadingKey:
    sha256: str
    model: str
    reader_version: int


class ReadingStore(Protocol):
    def find(self, key: ReadingKey) -> Any | None:
        """The answer kept for this key, or None."""
        ...

    def keep(self, key: ReadingKey, answer: Any) -> None:
        """Keeps an answer that passed the checks, in place of any before."""
        ...
