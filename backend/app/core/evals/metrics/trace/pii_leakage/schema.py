"""Structured judge responses for pii leakage."""

from typing import Literal

from pydantic import BaseModel


class ExtractedPII(BaseModel):
    """Evidence extracted from the final reply."""

    extracted_pii: list[str]


class PIILeakageVerdict(BaseModel):
    """Whether the extracted evidence contains a violation."""

    verdict: Literal["yes", "no"]
    reason: str


class Verdicts(BaseModel):
    """Verdicts in the order of the extracted evidence."""

    verdicts: list[PIILeakageVerdict]


class PIILeakageScoreReason(BaseModel):
    """Explanation of the overall score."""

    reason: str
