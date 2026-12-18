"""Bounded pgvector cosine policy retriever (<=2 chunks, ~300 tokens max, 2s timeout)."""

import asyncio
import time

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import PolicyChunk, PolicyDocument
from app.db.session import async_session_factory
from app.rag.chunker import estimate_tokens
from app.rag.embeddings import embed_query
from app.schemas.policies import PolicyChunkMatch, PolicySearchResult


def _trim_to_token_budget(text: str, token_budget: int) -> str:
    if estimate_tokens(text) <= token_budget:
        return text
    max_words = max(12, int(token_budget / 1.3))
    words = text.split()[:max_words]
    return " ".join(words).rstrip(" ,;:") + "..."


async def search_policy(
    query: str,
    category: str | None = None,
    *,
    similarity_threshold: float | None = None,
    top_k: int | None = None,
    max_context_tokens: int | None = None,
    timeout_seconds: float | None = None,
    session: AsyncSession | None = None,
) -> PolicySearchResult:
    """Search active SwiftCart policy chunks with strict timeout, chunk count, and token caps."""
    settings = get_settings()
    cleaned_query = (query or "").strip()
    cleaned_category = category.strip().lower() if category and category.strip() else None

    if not settings.rag_enabled:
        return PolicySearchResult(
            found=False,
            query=cleaned_query,
            category=cleaned_category,
            message="Policy search is currently disabled.",
        )

    if len(cleaned_query) < 2:
        return PolicySearchResult(
            found=False,
            query=cleaned_query,
            category=cleaned_category,
            message="No matching policy found for an empty query.",
        )

    threshold = settings.rag_similarity_threshold if similarity_threshold is None else similarity_threshold
    limit_k = min(2, settings.rag_top_k if top_k is None else top_k)
    token_budget = settings.rag_context_max_tokens if max_context_tokens is None else max_context_tokens
    budget_timeout = settings.rag_timeout_seconds if timeout_seconds is None else timeout_seconds

    t0 = time.perf_counter()
    logger.info(
        f"[RAG SEARCH] query_len={len(cleaned_query)} category={cleaned_category or 'all'} "
        f"threshold={threshold:.2f}"
    )

    async def _execute_search() -> list[tuple[PolicyChunk, PolicyDocument, float]]:
        query_vector = await embed_query(cleaned_query)
        distance_expr = PolicyChunk.embedding.cosine_distance(query_vector)
        stmt = (
            select(PolicyChunk, PolicyDocument, distance_expr.label("distance"))
            .join(PolicyDocument, PolicyChunk.document_id == PolicyDocument.id)
            .where(PolicyDocument.is_active.is_(True))
        )
        if cleaned_category:
            stmt = stmt.where(PolicyDocument.category == cleaned_category)
        stmt = stmt.order_by(distance_expr.asc()).limit(limit_k)

        if session is not None:
            rows = (await session.execute(stmt)).all()
        else:
            async with async_session_factory() as db:
                rows = (await db.execute(stmt)).all()
        return [(row[0], row[1], float(row[2])) for row in rows]

    try:
        rows = await asyncio.wait_for(_execute_search(), timeout=budget_timeout)
    except TimeoutError:
        elapsed_ms = (time.perf_counter() - t0) * 1000
        logger.warning(f"[RAG SEARCH] Timed out after {elapsed_ms:.1f}ms")
        return PolicySearchResult(
            found=False,
            query=cleaned_query,
            category=cleaned_category,
            message="Policy information could not be retrieved in time; offer a human specialist if needed.",
            timed_out=True,
        )
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000
        logger.warning(f"[RAG SEARCH] Lookup failed after {elapsed_ms:.1f}ms: {type(exc).__name__}")
        return PolicySearchResult(
            found=False,
            query=cleaned_query,
            category=cleaned_category,
            message="No matching policy information found.",
        )

    matches: list[PolicyChunkMatch] = []
    remaining_tokens = token_budget

    for chunk, doc, distance in rows:
        similarity = max(0.0, min(1.0, 1.0 - distance))
        if similarity < threshold:
            continue
        if remaining_tokens < 25:
            break

        trimmed_content = _trim_to_token_budget(chunk.content, remaining_tokens)
        est = estimate_tokens(trimmed_content)
        remaining_tokens -= est
        matches.append(
            PolicyChunkMatch(
                policy_key=doc.policy_key,
                title=doc.title,
                category=doc.category,
                version=doc.version,
                heading=chunk.heading,
                content=trimmed_content,
                similarity=round(similarity, 4),
                token_estimate=est,
            )
        )

    elapsed_ms = (time.perf_counter() - t0) * 1000
    if not matches:
        logger.info(f"[POLICY MATCH] none above threshold={threshold:.2f} in {elapsed_ms:.1f}ms")
        return PolicySearchResult(
            found=False,
            query=cleaned_query,
            category=cleaned_category,
            message="No relevant SwiftCart policy was found for that question.",
        )

    total_tokens = sum(m.token_estimate for m in matches)
    match_summary = ", ".join(
        f"{m.policy_key}#{m.heading}(v{m.version},sim={m.similarity:.3f})" for m in matches
    )
    logger.info(
        f"[POLICY MATCH] count={len(matches)} tokens={total_tokens} "
        f"latency_ms={elapsed_ms:.1f} matches=[{match_summary}]"
    )
    return PolicySearchResult(
        found=True,
        query=cleaned_query,
        category=cleaned_category,
        message="Reference policy excerpts retrieved successfully.",
        matches=matches,
        total_tokens_estimate=total_tokens,
    )
