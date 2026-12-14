"""Structured judge responses and coverage evidence for summarization."""

from typing import Literal

from pydantic import BaseModel


class Questions(BaseModel):
    """Closed-ended questions generated from the source document."""

    questions: list[str]


class Answers(BaseModel):
    """Whether the supplied text can answer each question."""

    answers: list[str]


class CoverageVerdict(BaseModel):
    """Answerability of a question given the source or summary."""

    question: str
    original_verdict: str
    summary_verdict: str


class AlignmentVerdict(BaseModel):
    """Whether the source supports a claim from the summary."""

    verdict: Literal["yes", "no", "borderline"]
    reason: str | None = None


class AlignmentVerdicts(BaseModel):
    """Alignment verdicts in summary claim order."""

    verdicts: list[AlignmentVerdict]


class SummarizationReason(BaseModel):
    """Explanation of the overall summarization score."""

    reason: str
