"""Acuan Mirip (DEC-031): finding Referensi Historis by the meaning of their
uraian, for Bantuan Estimasi.

An embedder turns texts into vectors: an uraian as a document, what is
searched as a query. Only those texts leave PRISM, never a price. Vectors are
kept per model, task and text, so the same text is never sent twice.
"""

import asyncio
import logging
from collections.abc import Collection, Mapping, Sequence
from typing import Literal, Protocol

from ..domain import similar as rules
from ..domain.estimate import Reference

logger = logging.getLogger("app.bank_data_oe.similar")

# An uraian of a Referensi Historis, or what the Evaluator searched.
Task = Literal["DOCUMENT", "QUERY"]
# Vectors of one call to the embedder, by text, once it has answered.
_Batch = asyncio.Future[dict[str, list[float]]]


class EmbeddingFailed(Exception):
    """No vectors came back. `code` is safe to log; it never carries a text."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class TextEmbedder(Protocol):
    # Vectors of different models are never compared.
    model: str

    async def embed(self, texts: Sequence[str], task: Task) -> list[list[float]]:
        """One vector per text, in order; raises EmbeddingFailed."""
        ...


class EmbeddingStore(Protocol):
    """Vectors kept per model, task and text."""

    def find(
        self, model: str, task: Task, texts: Collection[str]
    ) -> dict[str, list[float]]:
        """The vectors kept of these texts, by text."""
        ...

    def keep(
        self, model: str, task: Task, vectors: Mapping[str, Sequence[float]]
    ) -> None:
        """Keeps these vectors; one kept already stays as it is."""
        ...


class SimilarSearch:
    """Acuan Mirip of a search among references of its Satuan Standar.

    Vectors come from the store; those missing go to the embedder in one batch
    per task and are kept. A text another search is sending (OE Workspace asks
    a few estimates at once) is waited for, not sent again.
    """

    def __init__(
        self, embedder: TextEmbedder, store: EmbeddingStore, *, min_score: float
    ):
        self._embedder = embedder
        self._store = store
        self.min_score = min_score
        self._lock = asyncio.Lock()
        self._sending: dict[tuple[Task, str], _Batch] = {}

    async def find(
        self, searched: str, found: Sequence[Reference], others: Sequence[Reference]
    ) -> list[Reference]:
        """The Acuan Mirip of `searched`: `found` are the references its words
        found, `others` the rest of its Satuan Standar. Nothing is sent when
        words found enough or there is nothing to compare. Raises
        EmbeddingFailed."""
        others = [r for r in others if r.description.strip()]
        if len(found) >= rules.ENOUGH or not searched.strip() or not others:
            return []
        # Each uraian as written, once however many references hold it.
        documents = await self._vectors(
            "DOCUMENT", list(dict.fromkeys(r.description for r in others))
        )
        query = (await self._vectors("QUERY", [searched]))[searched]
        scored = [(r, rules.cosine(query, documents[r.description])) for r in others]
        return rules.similar(searched, found, scored, self.min_score)

    async def _vectors(self, task: Task, texts: list[str]) -> dict[str, list[float]]:
        model = self._embedder.model
        async with self._lock:
            # Seen before the store is read: a batch that ends meanwhile is
            # kept by then or still here to wait for.
            sending = dict(self._sending)
            vectors = await asyncio.to_thread(self._store.find, model, task, texts)
            missing = [t for t in texts if t not in vectors]
            waits = {sending[(task, t)] for t in missing if (task, t) in sending}
            mine = [t for t in missing if (task, t) not in sending]
            batch: _Batch | None = None
            if mine:
                batch = asyncio.get_running_loop().create_future()
                for text in mine:
                    self._sending[(task, text)] = batch
        if batch is not None:
            vectors.update(await self._send(task, mine, batch))
        for waited in waits:
            # Shielded: a search that gives up never cancels another's batch.
            vectors.update(await asyncio.shield(waited))
        return vectors

    async def _send(
        self, task: Task, texts: list[str], batch: _Batch
    ) -> dict[str, list[float]]:
        model = self._embedder.model
        try:
            answer = await self._embedder.embed(texts, task)
            if len(answer) != len(texts):
                raise EmbeddingFailed("INVALID_EMBEDDING")
            vectors = dict(zip(texts, answer, strict=True))
            await asyncio.to_thread(self._store.keep, model, task, vectors)
        except BaseException as exc:
            failed = (
                exc
                if isinstance(exc, EmbeddingFailed)
                else EmbeddingFailed("SEARCH_INTERRUPTED")
            )
            batch.set_exception(failed)
            # Marked as seen: no other search may be waiting for it.
            batch.exception()
            raise
        finally:
            # After the vectors are kept: a search that no longer sees the
            # batch finds them in the store.
            for text in texts:
                del self._sending[(task, text)]
        logger.info("TEXTS_EMBEDDED model=%s task=%s count=%s", model, task, len(texts))
        batch.set_result(vectors)
        return vectors
