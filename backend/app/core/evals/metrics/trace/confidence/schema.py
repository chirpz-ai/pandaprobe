"""Pydantic schemas for the confidence LLM judge's structured responses."""

from pydantic import BaseModel, Field

MAX_CONFIDENCE_SCORE = 10


class ConfidenceVerdict(BaseModel):
    """Score and reason returned by the G-Eval trajectory judge."""

    score: int = Field(ge=0, le=MAX_CONFIDENCE_SCORE, description="Integer score from the confidence rubric")
    reason: str = Field(description="Brief explanation citing the spans that drove the score")
