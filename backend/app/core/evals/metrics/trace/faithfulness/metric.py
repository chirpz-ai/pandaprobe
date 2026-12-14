"""Score whether the final answer contradicts the retrieved context."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from app.core.evals.metrics import register_metric
from app.core.evals.metrics.base import BaseMetric, MetricResult
from app.core.evals.metrics.trace.faithfulness.schema import Claims, FaithfulnessReason, Truths, Verdicts
from app.core.evals.metrics.trace.faithfulness.template import FaithfulnessTemplate
from app.core.evals.metrics.utils import message_text, require_evidence, retrieval_context

if TYPE_CHECKING:
    from app.core.traces.entities import Trace
    from app.infrastructure.llm.engine import LLMEngine


@register_metric("faithfulness")
class FaithfulnessMetric(BaseMetric):
    """Measure the share of answer claims that do not contradict retrieval."""

    name = "faithfulness"
    description = "Evaluates whether claims in the final answer contradict documents returned by retriever spans."

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Return example prompts for the judge stages."""
        return FaithfulnessTemplate.get_prompt_preview()

    async def evaluate(
        self,
        trace: Trace,
        llm: LLMEngine,
        *,
        threshold: float | None = None,
        model: str | None = None,
        session_traces: list[Trace] | None = None,
    ) -> MetricResult:
        """Extract both sets of assertions, then judge and explain contradictions."""
        effective_threshold = self.threshold if threshold is None else threshold
        user_input = message_text(trace.input, "user")
        actual_output = message_text(trace.output, "assistant")
        retrieved = retrieval_context(trace)
        require_evidence(input=user_input, output=actual_output, retrieval_context=retrieved)
        chunks = retrieved or []
        retrieved_truths, output_claims = await asyncio.gather(
            llm.generate_structured(
                prompt=FaithfulnessTemplate.generate_truths("\n\n".join(chunks)), response_schema=Truths, model=model
            ),
            llm.generate_structured(
                prompt=FaithfulnessTemplate.generate_claims(actual_output), response_schema=Claims, model=model
            ),
        )
        truths = retrieved_truths.truths
        claims = output_claims.claims

        verdicts = []
        if claims:
            judgment = await llm.generate_structured(
                prompt=FaithfulnessTemplate.generate_verdicts(claims, "\n\n".join(truths)),
                response_schema=Verdicts,
                model=model,
            )
            verdicts = judgment.verdicts
            if len(verdicts) != len(claims):
                raise ValueError(f"Expected {len(claims)} faithfulness verdicts, received {len(verdicts)}.")

        passing_count = sum(v.verdict in ("yes", "borderline") for v in verdicts)
        score = passing_count / len(verdicts) if verdicts else 1.0
        contradictions = [v.reason for v in verdicts if v.verdict == "no"]
        reason = await llm.generate_structured(
            prompt=FaithfulnessTemplate.generate_reason(contradictions, score),
            response_schema=FaithfulnessReason,
            model=model,
        )
        return MetricResult(
            score=score,
            reason=reason.reason,
            metadata={
                "truths": truths,
                "claims": claims,
                "verdicts": [v.model_dump() for v in verdicts],
                "retrieval_context_count": len(chunks),
                "threshold": effective_threshold,
                "success": score >= effective_threshold,
            },
        )
