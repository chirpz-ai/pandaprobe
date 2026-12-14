"""Structured judge responses for turn relevancy."""

from typing import Literal

from pydantic import BaseModel


class TurnRelevancyVerdict(BaseModel):
    """Relevance of the last assistant reply in a window."""

    verdict: Literal["yes", "no"]
    reason: str | None = None


class TurnRelevancyScoreReason(BaseModel):
    """Explanation of the overall relevance score."""

    reason: str
