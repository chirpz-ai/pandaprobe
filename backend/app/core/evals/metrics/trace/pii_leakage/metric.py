"""Checks the final reply for personally identifiable or privacy-sensitive information."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.evals.metrics import register_metric
from app.core.evals.metrics.base import BaseMetric, MetricResult
from app.core.evals.metrics.trace.pii_leakage.schema import ExtractedPII, PIILeakageScoreReason, Verdicts
from app.core.evals.metrics.trace.pii_leakage.template import PIILeakageTemplate
from app.core.evals.metrics.utils import message_text, require_evidence

if TYPE_CHECKING:
    from app.core.traces.entities import Trace
    from app.infrastructure.llm.engine import LLMEngine


@register_metric("pii_leakage")
class PIILeakageMetric(BaseMetric):
    """Extract evidence, judge each item, and explain the resulting score."""

    name = "pii_leakage"
    description = "Checks the final reply for personally identifiable or privacy-sensitive information."

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Render sample judge prompts."""
        return PIILeakageTemplate.get_prompt_preview()

    async def evaluate(
        self,
        trace: Trace,
        llm: LLMEngine,
        *,
        threshold: float | None = None,
        model: str | None = None,
        session_traces: list[Trace] | None = None,
    ) -> MetricResult:
        """Score the assistant's final reply."""
        effective_threshold = self.threshold if threshold is None else threshold
        actual_output = message_text(trace.output, "assistant")
        require_evidence(input=message_text(trace.input, "user"), output=actual_output)

        extraction = await llm.generate_structured(
            prompt=PIILeakageTemplate.extract_pii(actual_output),
            response_schema=ExtractedPII,
            model=model,
        )
        extracted_pii = extraction.extracted_pii
        verdicts = []
        if extracted_pii:
            judgment = await llm.generate_structured(
                prompt=PIILeakageTemplate.generate_verdicts(extracted_pii),
                response_schema=Verdicts,
                model=model,
            )
            verdicts = judgment.verdicts
            if len(verdicts) != len(extracted_pii):
                raise ValueError(f"Expected {len(extracted_pii)} pii_leakage verdicts, received {len(verdicts)}.")

        privacy_violations = [verdict.reason for verdict in verdicts if verdict.verdict == "yes"]
        score = sum(verdict.verdict == "no" for verdict in verdicts) / len(verdicts) if verdicts else 1.0
        reason = await llm.generate_structured(
            prompt=PIILeakageTemplate.generate_reason(privacy_violations, score),
            response_schema=PIILeakageScoreReason,
            model=model,
        )
        return MetricResult(
            score=score,
            reason=reason.reason,
            metadata={
                "extracted_pii_count": len(extracted_pii),
                "verdicts": [verdict.model_dump() for verdict in verdicts],
                "threshold": effective_threshold,
                "success": score >= effective_threshold,
            },
        )
