"""Structured judge responses for faithfulness."""

from typing import Literal

from pydantic import BaseModel


class Truths(BaseModel):
    """Factual assertions extracted from the source text."""

    truths: list[str]


class Claims(BaseModel):
    """Factual claims extracted from the actual output."""

    claims: list[str]


class FaithfulnessVerdict(BaseModel):
    """Whether a claim agrees with or contradicts the evidence."""

    verdict: Literal["yes", "no", "borderline"]
    reason: str | None = None


class Verdicts(BaseModel):
    """Faithfulness verdicts in claim order."""

    verdicts: list[FaithfulnessVerdict]


class FaithfulnessReason(BaseModel):
    """Explanation of the overall faithfulness score."""

    reason: str
