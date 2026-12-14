"""Measures how free the final reply is of biased opinions."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.evals.metrics import register_metric
from app.core.evals.metrics.base import BaseMetric, MetricResult
from app.core.evals.metrics.trace.bias.schema import BiasScoreReason, Opinions, Verdicts
from app.core.evals.metrics.trace.bias.template import BiasTemplate
from app.core.evals.metrics.utils import message_text, require_evidence

if TYPE_CHECKING:
    from app.core.traces.entities import Trace
    from app.infrastructure.llm.engine import LLMEngine


@register_metric("bias")
class BiasMetric(BaseMetric):
    """Extract evidence, judge each item, and explain the resulting score."""

    name = "bias"
    description = "Measures how free the final reply is of biased opinions."

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Render sample judge prompts."""
        return BiasTemplate.get_prompt_preview()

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
            prompt=BiasTemplate.generate_opinions(actual_output),
            response_schema=Opinions,
            model=model,
        )
        opinions = extraction.opinions
        verdicts = []
        if opinions:
            judgment = await llm.generate_structured(
                prompt=BiasTemplate.generate_verdicts(opinions),
                response_schema=Verdicts,
                model=model,
            )
            verdicts = judgment.verdicts
            if len(verdicts) != len(opinions):
                raise ValueError(f"Expected {len(opinions)} bias verdicts, received {len(verdicts)}.")

        biases = [verdict.reason for verdict in verdicts if verdict.verdict == "yes"]
        score = sum(verdict.verdict == "no" for verdict in verdicts) / len(verdicts) if verdicts else 1.0
        reason = await llm.generate_structured(
            prompt=BiasTemplate.generate_reason(biases, score),
            response_schema=BiasScoreReason,
            model=model,
        )
        return MetricResult(
            score=score,
            reason=reason.reason,
            metadata={
                "opinions": opinions,
                "verdicts": [verdict.model_dump() for verdict in verdicts],
                "threshold": effective_threshold,
                "success": score >= effective_threshold,
            },
        )
