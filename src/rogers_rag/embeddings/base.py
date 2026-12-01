"""Embedding provider interface.

Not implemented yet (no provider chosen – design doc decision D1). The ingestion pipeline stops at
chunks stored with ``embedding_status='PENDING'``; an embedding job will read them with
``SqliteStore.iter_chunks(embedding_status="PENDING")``, embed ``chunk.text`` (label + body) and
upload vectors + metadata to the vector store.
"""

from __future__ import annotations

from typing import Protocol


class Embedder(Protocol):
    model_name: str
    dimensions: int

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...
