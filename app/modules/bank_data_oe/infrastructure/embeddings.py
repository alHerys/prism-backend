"""Acuan Mirip infrastructure: Gemini as the embedder, PostgreSQL as the store,
and the search built from the settings.

Gemini `gemini-embedding-001` gives 768 numbers per text (PRISM_EMBEDDING_MODEL
may name another Gemini embedding model), with the time limits and retries of
the Gemini client. An uraian goes as RETRIEVAL_DOCUMENT, what is searched as
RETRIEVAL_QUERY.
"""

import hashlib
from collections.abc import Collection, Mapping, Sequence

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import Settings
from app.core.database import Database
from app.modules.extraction.contracts import ExtractionFailed
from app.modules.extraction.providers.gemini import GeminiProvider
from app.modules.extraction.selection import select_embedding_client

from ..application.similar import (
    EmbeddingFailed,
    SimilarSearch,
    Task,
    TextEmbedder,
)
from .tables import TextEmbeddingRow

DIMENSIONS = 768
GEMINI_TASKS: dict[Task, str] = {
    "DOCUMENT": "RETRIEVAL_DOCUMENT",
    "QUERY": "RETRIEVAL_QUERY",
}


class GeminiTextEmbedder:
    """TextEmbedder over the Gemini client, its failures as EmbeddingFailed."""

    def __init__(self, client: GeminiProvider):
        self._client = client
        self.model = client.model

    async def embed(self, texts: Sequence[str], task: Task) -> list[list[float]]:
        try:
            return await self._client.embed(texts, GEMINI_TASKS[task], DIMENSIONS)
        except ExtractionFailed as exc:
            raise EmbeddingFailed(exc.code) from exc


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class StoredEmbeddings:
    """EmbeddingStore in PostgreSQL (`text_embeddings`), each call its own
    short transaction: no connection is held while the embedder answers."""

    def __init__(self, database: Database):
        self.database = database

    def find(
        self, model: str, task: Task, texts: Collection[str]
    ) -> dict[str, list[float]]:
        by_hash = {_sha256(text): text for text in texts}
        if not by_hash:
            return {}
        row = TextEmbeddingRow
        with self.database.transaction() as db:
            found = db.execute(
                select(row.text_sha256, row.text, row.vector).where(
                    row.model == model,
                    row.task == task,
                    row.text_sha256.in_(by_hash),
                )
            ).all()
        return {
            text: list(vector)
            for sha256, text, vector in found
            if by_hash.get(sha256) == text
        }

    def keep(
        self, model: str, task: Task, vectors: Mapping[str, Sequence[float]]
    ) -> None:
        if not vectors:
            return
        rows = [
            {
                "model": model,
                "task": task,
                "text_sha256": _sha256(text),
                "text": text,
                "vector": list(vector),
            }
            for text, vector in vectors.items()
        ]
        with self.database.transaction() as db:
            db.execute(
                insert(TextEmbeddingRow)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["model", "task", "text_sha256"])
            )


def build_similar_search(
    settings: Settings, database: Database, embedder: TextEmbedder | None = None
) -> SimilarSearch | None:
    """The search for Acuan Mirip, or None when it is off: only while external
    providers are allowed (DEC-021, DEC-028), whatever the embedder, and with
    Gemini only when a key is set. Off, Bantuan Estimasi matches words only."""
    if not settings.extraction_external_allowed:
        return None
    if embedder is None:
        if not settings.gemini_api_key.get_secret_value():
            return None
        embedder = GeminiTextEmbedder(select_embedding_client(settings))
    return SimilarSearch(
        embedder, StoredEmbeddings(database), min_score=settings.similar_min_score
    )
