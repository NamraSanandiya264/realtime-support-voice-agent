"""Idempotent Markdown knowledge-base ingestion script for pgvector."""

import asyncio
from dataclasses import dataclass
from pathlib import Path

from loguru import logger
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import BACKEND_DIR, get_settings
from app.db.models import PolicyChunk, PolicyDocument
from app.db.session import async_session_factory, close_db, init_db
from app.rag.chunker import parse_and_chunk_markdown
from app.rag.embeddings import embed_passages


@dataclass(frozen=True)
class IngestSummary:
    """Summary counts from a policy ingestion run."""

    documents_processed: int
    documents_skipped: int
    documents_updated: int
    chunks_written: int


async def ingest_directory(
    kb_dir: Path | None = None,
    *,
    session: AsyncSession | None = None,
) -> IngestSummary:
    """Ingest Markdown policy documents, skipping unchanged hashes and deactivating old versions."""
    settings = get_settings()
    target_dir = kb_dir or (BACKEND_DIR / "knowledge_base")
    files = sorted(target_dir.glob("*.md"))

    processed = 0
    skipped = 0
    updated = 0
    chunks_written = 0

    async def _run(db: AsyncSession) -> None:
        nonlocal processed, skipped, updated, chunks_written
        for md_path in files:
            doc_draft = parse_and_chunk_markdown(
                md_path,
                max_chunk_tokens=settings.rag_chunk_max_tokens,
                overlap_tokens=settings.rag_chunk_overlap_tokens,
            )
            processed += 1

            existing_same_ver = await db.scalar(
                select(PolicyDocument).where(
                    PolicyDocument.policy_key == doc_draft.policy_key,
                    PolicyDocument.version == doc_draft.version,
                )
            )
            if (
                existing_same_ver is not None
                and existing_same_ver.is_active
                and existing_same_ver.content_hash == doc_draft.content_hash
            ):
                skipped += 1
                continue

            # Deactivate any older versions for this policy_key
            await db.execute(
                update(PolicyDocument)
                .where(
                    PolicyDocument.policy_key == doc_draft.policy_key,
                    PolicyDocument.version != doc_draft.version,
                    PolicyDocument.is_active.is_(True),
                )
                .values(is_active=False)
            )

            embeddings = await embed_passages([chunk.content for chunk in doc_draft.chunks])

            if existing_same_ver is not None:
                # Re-ingest updated content for the same version cleanly
                existing_same_ver.title = doc_draft.title
                existing_same_ver.category = doc_draft.category
                existing_same_ver.source_path = doc_draft.source_path
                existing_same_ver.content_hash = doc_draft.content_hash
                existing_same_ver.effective_from = doc_draft.effective_from
                existing_same_ver.is_active = True
                await db.execute(
                    delete(PolicyChunk).where(PolicyChunk.document_id == existing_same_ver.id)
                )
                db_doc = existing_same_ver
            else:
                db_doc = PolicyDocument(
                    policy_key=doc_draft.policy_key,
                    title=doc_draft.title,
                    category=doc_draft.category,
                    version=doc_draft.version,
                    source_path=doc_draft.source_path,
                    content_hash=doc_draft.content_hash,
                    effective_from=doc_draft.effective_from,
                    is_active=True,
                )
                db.add(db_doc)
                await db.flush()

            for chunk_draft, vector in zip(doc_draft.chunks, embeddings, strict=True):
                db.add(
                    PolicyChunk(
                        document_id=db_doc.id,
                        chunk_index=chunk_draft.chunk_index,
                        heading=chunk_draft.heading,
                        content=chunk_draft.content,
                        embedding=vector,
                        chunk_metadata=chunk_draft.metadata,
                    )
                )
                chunks_written += 1

            updated += 1

        await db.commit()

    if session is not None:
        await _run(session)
    else:
        async with async_session_factory() as db:
            await _run(db)

    summary = IngestSummary(
        documents_processed=processed,
        documents_skipped=skipped,
        documents_updated=updated,
        chunks_written=chunks_written,
    )
    logger.info(
        f"[RAG INGEST] processed={summary.documents_processed} "
        f"updated={summary.documents_updated} skipped={summary.documents_skipped} "
        f"chunks={summary.chunks_written}"
    )
    return summary


async def _main() -> None:
    try:
        await init_db()
        await ingest_directory()
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(_main())
