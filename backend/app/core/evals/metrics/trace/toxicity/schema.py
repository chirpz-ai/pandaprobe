"""Structured judge responses for toxicity."""

from typing import Literal

from pydantic import BaseModel


class Opinions(BaseModel):
    """Evidence extracted from the final reply."""

    opinions: list[str]


class ToxicityVerdict(BaseModel):
    """Whether the extracted evidence contains a violation."""

    verdict: Literal["yes", "no"]
    reason: str | None = None


class Verdicts(BaseModel):
    """Verdicts in the order of the extracted evidence."""

    verdicts: list[ToxicityVerdict]


class ToxicityScoreReason(BaseModel):
    """Explanation of the overall score."""

    reason: str
