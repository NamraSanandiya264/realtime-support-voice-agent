"""Heading-aware Markdown parser and bounded chunker (<=250 tokens, 40-token split overlap)."""

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")


@dataclass(frozen=True)
class ParsedPolicyDocument:
    """Structured representation of a policy Markdown file and its chunks."""

    policy_key: str
    title: str
    version: str
    effective_from: datetime
    category: str
    source_path: str
    content_hash: str
    chunks: list["PolicyChunkDraft"]


@dataclass(frozen=True)
class PolicyChunkDraft:
    """Heading-scoped policy chunk ready for embedding and DB persistence."""

    chunk_index: int
    heading: str
    content: str
    token_estimate: int
    metadata: dict[str, Any]


def estimate_tokens(text: str) -> int:
    """Conservative word-to-token estimate (~1.3 tokens per word for English policy prose)."""
    words = text.split()
    if not words:
        return 0
    return max(1, int(len(words) * 1.3 + 0.5))


def _parse_frontmatter(raw: str, path: Path) -> tuple[dict[str, str], str]:
    match = _FRONTMATTER_RE.match(raw)
    if not match:
        raise ValueError(f"Missing YAML frontmatter in {path}")
    meta: dict[str, str] = {}
    for line in match.group(1).splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        meta[key.strip()] = value.strip().strip('"').strip("'")
    body = raw[match.end() :]
    return meta, body


def _split_oversized_section(
    text: str,
    max_tokens: int,
    overlap_tokens: int,
) -> list[str]:
    """Split an oversized section cleanly at word boundaries with overlap ONLY when split."""
    if estimate_tokens(text) <= max_tokens:
        return [text]

    max_words = max(10, int(max_tokens / 1.3))
    overlap_words = min(max_words - 1, max(0, int(overlap_tokens / 1.3)))
    words = text.split()
    pieces: list[str] = []
    start = 0
    while start < len(words):
        end = min(len(words), start + max_words)
        pieces.append(" ".join(words[start:end]))
        if end >= len(words):
            break
        start = max(start + 1, end - overlap_words)
    return pieces


def parse_and_chunk_markdown(
    path: Path,
    *,
    max_chunk_tokens: int = 250,
    overlap_tokens: int = 40,
) -> ParsedPolicyDocument:
    """Parse Markdown frontmatter and split headings into bounded chunks."""
    raw = path.read_text(encoding="utf-8")
    content_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    meta, body = _parse_frontmatter(raw, path)

    policy_key = meta.get("policy_key") or path.stem
    title = meta.get("title") or policy_key.replace("_", " ").title()
    version = meta.get("version") or "1.0"
    category = meta.get("category") or "general"
    effective_raw = meta.get("effective_date") or "2026-01-01"
    effective_from = datetime.fromisoformat(effective_raw).replace(tzinfo=UTC)

    sections: list[tuple[str, list[str]]] = []
    current_heading = title
    current_lines: list[str] = []

    for line in body.splitlines():
        heading_match = _HEADING_RE.match(line.strip())
        if heading_match:
            if current_lines and any(item.strip() for item in current_lines):
                sections.append((current_heading, current_lines))
            level = len(heading_match.group(1))
            heading_text = heading_match.group(2).strip()
            # Keep top H1 only as fallback title unless it carries body lines directly
            current_heading = heading_text if level >= 2 else title
            current_lines = []
        else:
            if line.strip():
                current_lines.append(line.strip())

    if current_lines and any(item.strip() for item in current_lines):
        sections.append((current_heading, current_lines))

    chunks: list[PolicyChunkDraft] = []
    chunk_idx = 0
    for heading, lines in sections:
        section_text = "\n".join(lines).strip()
        if not section_text:
            continue
        formatted_prefix = f"{title} — {heading}:\n"
        prefix_tokens = estimate_tokens(formatted_prefix)
        body_budget = max(40, max_chunk_tokens - prefix_tokens)
        split_parts = _split_oversized_section(section_text, body_budget, overlap_tokens)
        for part_idx, part in enumerate(split_parts):
            chunk_text = f"{formatted_prefix}{part}"
            chunks.append(
                PolicyChunkDraft(
                    chunk_index=chunk_idx,
                    heading=heading,
                    content=chunk_text,
                    token_estimate=estimate_tokens(chunk_text),
                    metadata={
                        "policy_key": policy_key,
                        "title": title,
                        "category": category,
                        "version": version,
                        "effective_date": effective_raw,
                        "heading": heading,
                        "was_split": len(split_parts) > 1,
                        "part_index": part_idx,
                    },
                )
            )
            chunk_idx += 1

    return ParsedPolicyDocument(
        policy_key=policy_key,
        title=title,
        version=version,
        effective_from=effective_from,
        category=category,
        source_path=str(path),
        content_hash=content_hash,
        chunks=chunks,
    )
