"""Off-loop FastEmbed wrapper for BAAI/bge-small-en-v1.5 (384-dim)."""

import asyncio
import threading
from typing import Sequence

from fastembed import TextEmbedding

from app.config import get_settings

_model_lock = threading.Lock()
_embedding_model: TextEmbedding | None = None


def _get_model() -> TextEmbedding:
    """Lazy-load and cache the FastEmbed TextEmbedding model thread-safely."""
    global _embedding_model
    if _embedding_model is None:
        with _model_lock:
            if _embedding_model is None:
                settings = get_settings()
                _embedding_model = TextEmbedding(model_name=settings.embedding_model)
    return _embedding_model


def _embed_query_sync(text: str) -> list[float]:
    model = _get_model()
    vectors = list(model.query_embed([text]))
    return vectors[0].tolist()


def _embed_passages_sync(texts: Sequence[str]) -> list[list[float]]:
    if not texts:
        return []
    model = _get_model()
    vectors = list(model.passage_embed(list(texts)))
    return [vec.tolist() for vec in vectors]


def count_tokens_approx(text: str) -> int:
    """Estimate token count cleanly using FastEmbed tokenizer when loaded, else 1.3x word count."""
    cleaned = text.strip()
    if not cleaned:
        return 0
    if _embedding_model is not None and hasattr(_embedding_model, "model"):
        tokenizer = getattr(_embedding_model.model, "tokenizer", None)
        if tokenizer is not None:
            return len(tokenizer.encode(cleaned).ids)
    # Deterministic upper-bound approximation (~1.3 tokens/word)
    return max(1, int(len(cleaned.split()) * 1.3 + 0.5))


async def warmup_embeddings() -> None:
    """Warm up the embedding runtime off the event loop before serving requests."""
    await asyncio.to_thread(_get_model)


async def embed_query(text: str) -> list[float]:
    """Generate a single 384-dim query embedding off the event loop."""
    return await asyncio.to_thread(_embed_query_sync, text)


async def embed_passages(texts: Sequence[str]) -> list[list[float]]:
    """Generate passage embeddings for policy chunks off the event loop."""
    return await asyncio.to_thread(_embed_passages_sync, texts)
