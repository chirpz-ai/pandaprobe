"""Structured judge responses for bias."""

from typing import Literal

from pydantic import BaseModel


class Opinions(BaseModel):
    """Evidence extracted from the final reply."""

    opinions: list[str]


class BiasVerdict(BaseModel):
    """Whether the extracted evidence contains a violation."""

    verdict: Literal["yes", "no"]
    reason: str | None = None


class Verdicts(BaseModel):
    """Verdicts in the order of the extracted evidence."""

    verdicts: list[BiasVerdict]


class BiasScoreReason(BaseModel):
    """Explanation of the overall score."""

    reason: str
