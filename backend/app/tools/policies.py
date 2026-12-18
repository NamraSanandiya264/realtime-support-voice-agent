"""Policy search tool wrapper validating inputs with Pydantic."""

from pydantic import BaseModel, Field

from app.rag.retriever import search_policy as _rag_search_policy
from app.schemas.policies import PolicySearchResult


class PolicySearchInput(BaseModel):
    query: str = Field(min_length=2, max_length=300)
    category: str | None = Field(default=None, max_length=64)


async def search_policy(query: str, category: str | None = None) -> PolicySearchResult:
    """Validate tool parameters and retrieve up to 2 reference policy chunks (~300 tokens)."""
    validated = PolicySearchInput(query=query, category=category)
    return await _rag_search_policy(validated.query, category=validated.category)
