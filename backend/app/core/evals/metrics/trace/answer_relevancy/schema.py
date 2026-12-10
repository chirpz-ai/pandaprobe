"""Structured judge responses for answer relevancy."""

from typing import Literal

from pydantic import BaseModel


class Statements(BaseModel):
    """Statements extracted from the output."""

    statements: list[str]


class AnswerRelevancyVerdict(BaseModel):
    """Relevance of a single statement to the input."""

    verdict: Literal["yes", "no", "borderline"]
    reason: str | None = None


class Verdicts(BaseModel):
    """Relevance verdicts in statement order."""

    verdicts: list[AnswerRelevancyVerdict]


class AnswerRelevancyReason(BaseModel):
    """Explanation of the overall relevance score."""

    reason: str
