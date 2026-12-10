"""Score how much of the retrieved content is relevant to the user input."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from app.core.evals.metrics import register_metric
from app.core.evals.metrics.base import BaseMetric, MetricResult
from app.core.evals.metrics.trace.contextual_relevancy.schema import (
    ContextualRelevancyReason,
    ContextualRelevancyVerdicts,
)
from app.core.evals.metrics.trace.contextual_relevancy.template import ContextualRelevancyTemplate
from app.core.evals.metrics.utils import message_text, require_evidence, retrieval_context

if TYPE_CHECKING:
    from app.core.traces.entities import Trace
    from app.infrastructure.llm.engine import LLMEngine


@register_metric("contextual_relevancy")
class ContextualRelevancyMetric(BaseMetric):
    """Measure the share of retrieved statements relevant to the input."""

    name = "contextual_relevancy"
    description = "Evaluates how relevant the statements returned by retriever spans are to the user input."

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Return example prompts for the judge stages."""
        return ContextualRelevancyTemplate.get_prompt_preview()

    async def evaluate(
        self,
        trace: Trace,
        llm: LLMEngine,
        *,
        threshold: float | None = None,
        model: str | None = None,
        session_traces: list[Trace] | None = None,
    ) -> MetricResult:
        """Judge each retrieved chunk and explain the combined score."""
        effective_threshold = self.threshold if threshold is None else threshold
        user_input = message_text(trace.input, "user")
        chunks = retrieval_context(trace)
        require_evidence(input=user_input, retrieval_context=chunks)
        chunk_results = await asyncio.gather(
            *(
                llm.generate_structured(
                    prompt=ContextualRelevancyTemplate.generate_verdicts(user_input, chunk),
                    response_schema=ContextualRelevancyVerdicts,
                    model=model,
                )
                for chunk in chunks or []
            )
        )
        verdicts = [verdict for chunk in chunk_results for verdict in chunk.verdicts]
        relevant_statements = [v.statement for v in verdicts if v.verdict == "yes"]
        irrelevant_statements = [v.reason for v in verdicts if v.verdict == "no"]
        score = len(relevant_statements) / len(verdicts) if verdicts else 0.0
        reason = await llm.generate_structured(
            prompt=ContextualRelevancyTemplate.generate_reason(
                user_input, irrelevant_statements, relevant_statements, score
            ),
            response_schema=ContextualRelevancyReason,
            model=model,
        )
        return MetricResult(
            score=score,
            reason=reason.reason,
            metadata={
                "chunk_verdicts": [chunk.model_dump()["verdicts"] for chunk in chunk_results],
                "threshold": effective_threshold,
                "success": score >= effective_threshold,
            },
        )
