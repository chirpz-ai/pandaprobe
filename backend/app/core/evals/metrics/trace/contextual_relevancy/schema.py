"""Structured judge responses for contextual relevancy."""

from typing import Literal

from pydantic import BaseModel


class ContextualRelevancyVerdict(BaseModel):
    """A retrieved statement and its relevance to the input."""

    statement: str
    verdict: Literal["yes", "no"]
    reason: str | None = None


class ContextualRelevancyVerdicts(BaseModel):
    """Relevance verdicts for statements in a retrieved chunk."""

    verdicts: list[ContextualRelevancyVerdict]


class ContextualRelevancyReason(BaseModel):
    """Explanation of the overall contextual relevancy score."""

    reason: str
