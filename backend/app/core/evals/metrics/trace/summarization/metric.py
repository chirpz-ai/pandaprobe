"""Score factual alignment and information coverage of a summary."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from app.core.evals.metrics import register_metric
from app.core.evals.metrics.base import BaseMetric, MetricResult
from app.core.evals.metrics.trace.faithfulness.schema import Claims, Truths
from app.core.evals.metrics.trace.summarization.schema import (
    AlignmentVerdict,
    AlignmentVerdicts,
    Answers,
    CoverageVerdict,
    Questions,
    SummarizationReason,
)
from app.core.evals.metrics.trace.summarization.template import SummarizationTemplate
from app.core.evals.metrics.utils import message_text, require_evidence

if TYPE_CHECKING:
    from app.core.traces.entities import Trace
    from app.infrastructure.llm.engine import LLMEngine


@register_metric("summarization")
class SummarizationMetric(BaseMetric):
    """Measure how accurately and completely an answer summarizes the input."""

    name = "summarization"
    description = (
        "Evaluates factual alignment and coverage when the trace input is the source and output is its summary."
    )

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Return example prompts for the judge stages."""
        return SummarizationTemplate.get_prompt_preview()

    async def evaluate(
        self,
        trace: Trace,
        llm: LLMEngine,
        *,
        threshold: float | None = None,
        model: str | None = None,
        session_traces: list[Trace] | None = None,
    ) -> MetricResult:
        """Extract facts, judge coverage and alignment, and explain the lower score."""
        effective_threshold = self.threshold if threshold is None else threshold
        original_text = message_text(trace.input, "user")
        summary = message_text(trace.output, "assistant")
        require_evidence(input=original_text, output=summary)
        source_truths, summary_claims = await asyncio.gather(
            llm.generate_structured(
                prompt=SummarizationTemplate.generate_truths(original_text), response_schema=Truths, model=model
            ),
            llm.generate_structured(
                prompt=SummarizationTemplate.generate_claims(summary), response_schema=Claims, model=model
            ),
        )
        truths = source_truths.truths
        claims = summary_claims.claims
        coverage, alignment = await asyncio.gather(
            self._generate_coverage_verdicts(llm, model, original_text, summary),
            self._generate_alignment_verdicts(llm, model, truths, claims),
        )

        aligned_count = sum(v.verdict == "yes" for v in alignment)
        alignment_score = aligned_count / len(alignment) if alignment else 0.0
        answerable = [v for v in coverage if v.original_verdict.strip().lower() == "yes"]
        covered_count = sum(v.summary_verdict.strip().lower() == "yes" for v in answerable)
        coverage_score = covered_count / len(answerable) if answerable else 0.0
        score = min(alignment_score, coverage_score)

        contradictions = [v.reason for v in alignment if v.verdict == "no"]
        redundancies = [v.reason for v in alignment if v.verdict == "borderline"]
        missed_questions = [v.question for v in answerable if v.summary_verdict.strip().lower() == "no"]
        reason = await llm.generate_structured(
            prompt=SummarizationTemplate.generate_reason(contradictions, redundancies, missed_questions, score),
            response_schema=SummarizationReason,
            model=model,
        )
        return MetricResult(
            score=score,
            reason=reason.reason,
            metadata={
                "truths": truths,
                "claims": claims,
                "alignment_verdicts": [v.model_dump() for v in alignment],
                "coverage_verdicts": [v.model_dump() for v in coverage],
                "score_breakdown": {"alignment": alignment_score, "coverage": coverage_score},
                "threshold": effective_threshold,
                "success": score >= effective_threshold,
            },
        )

    @staticmethod
    async def _generate_coverage_verdicts(
        llm: LLMEngine, model: str | None, original_text: str, summary: str
    ) -> list[CoverageVerdict]:
        assessment = await llm.generate_structured(
            prompt=SummarizationTemplate.generate_questions(original_text), response_schema=Questions, model=model
        )
        questions = assessment.questions
        original, condensed = await asyncio.gather(
            llm.generate_structured(
                prompt=SummarizationTemplate.generate_answers(original_text, questions),
                response_schema=Answers,
                model=model,
            ),
            llm.generate_structured(
                prompt=SummarizationTemplate.generate_answers(summary, questions), response_schema=Answers, model=model
            ),
        )
        if not len(original.answers) == len(condensed.answers) == len(questions):
            raise ValueError(
                f"Number of answers generated must match the number of assessment questions ({len(questions)}). "
                f"Got {len(original.answers)} for the original text and {len(condensed.answers)} for the summary."
            )
        return [
            CoverageVerdict(question=question, original_verdict=source_answer, summary_verdict=summary_answer)
            for question, source_answer, summary_answer in zip(
                questions, original.answers, condensed.answers, strict=True
            )
        ]

    @staticmethod
    async def _generate_alignment_verdicts(
        llm: LLMEngine, model: str | None, truths: list[str], claims: list[str]
    ) -> list[AlignmentVerdict]:
        if not claims:
            return []
        judgment = await llm.generate_structured(
            prompt=SummarizationTemplate.generate_alignment_verdicts("\n\n".join(truths), claims),
            response_schema=AlignmentVerdicts,
            model=model,
        )
        if len(judgment.verdicts) != len(claims):
            raise ValueError(
                f"Expected {len(claims)} summarization alignment verdicts, received {len(judgment.verdicts)}."
            )
        return judgment.verdicts
