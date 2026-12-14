"""Structured judge responses for conversation completeness."""

from typing import Literal

from pydantic import BaseModel


class UserIntentions(BaseModel):
    """Distinct intentions extracted from the user's messages."""

    intentions: list[str]


class ConversationCompletenessVerdict(BaseModel):
    """Whether the conversation satisfied one user intention."""

    verdict: Literal["yes", "no"]
    reason: str | None = None


class ConversationCompletenessScoreReason(BaseModel):
    """Explanation of the overall completeness score."""

    reason: str
