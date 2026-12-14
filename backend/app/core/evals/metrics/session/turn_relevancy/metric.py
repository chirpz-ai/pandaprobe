"""Evaluate assistant replies in the context of previous interactions."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from app.core.evals.metrics import register_session_metric
from app.core.evals.metrics.base import BaseSessionMetric, MetricResult
from app.core.evals.metrics.session.conversation import conversation_turns
from app.core.evals.metrics.session.turn_relevancy.schema import TurnRelevancyScoreReason, TurnRelevancyVerdict
from app.core.evals.metrics.session.turn_relevancy.template import TurnRelevancyTemplate

if TYPE_CHECKING:
    from app.core.traces.entities import Trace
    from app.infrastructure.llm.engine import LLMEngine


WINDOW_SIZE = 10


@register_session_metric("turn_relevancy")
class TurnRelevancyMetric(BaseSessionMetric):
    """Judge each reply against a sliding window of conversation interactions."""

    name = "turn_relevancy"
    description = "Evaluates how relevant assistant replies are to the preceding conversation."
    requires_trace_signals = False

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Render sample judge prompts."""
        return TurnRelevancyTemplate.get_prompt_preview()

    async def evaluate(
        self,
        session_id: str,
        traces: list[Trace],
        llm: LLMEngine,
        *,
        model: str | None = None,
        signal_weights: dict[str, float] | None = None,
        precomputed_signals: dict[str, dict[str, float]] | None = None,
    ) -> MetricResult:
        """Score replies in windows of up to ten completed interactions."""
        turns = conversation_turns(traces)
        replies = [index for index, turn in enumerate(turns) if turn["role"] == "assistant"]
        interaction_starts = [0, *(index + 1 for index in replies[:-1])]
        windows = [
            turns[interaction_starts[max(0, index - WINDOW_SIZE + 1)] : reply + 1]
            for index, reply in enumerate(replies)
        ]
        verdicts = await asyncio.gather(
            *(
                llm.generate_structured(
                    prompt=TurnRelevancyTemplate.generate_verdicts(window),
                    response_schema=TurnRelevancyVerdict,
                    model=model,
                )
                for window in windows
            )
        )
        score = sum(verdict.verdict == "yes" for verdict in verdicts) / len(verdicts)
        irrelevancies = [
            {"message number": str(index), "reason": verdict.reason}
            for index, verdict in enumerate(verdicts, start=1)
            if verdict.verdict == "no"
        ]
        reason = await llm.generate_structured(
            prompt=TurnRelevancyTemplate.generate_reason(irrelevancies, score),
            response_schema=TurnRelevancyScoreReason,
            model=model,
        )
        return MetricResult(
            score=score,
            reason=reason.reason,
            metadata={
                "turn_count": len(turns),
                "window_size": WINDOW_SIZE,
                "verdicts": [
                    {"turn_index": index + 1, **verdict.model_dump()}
                    for index, verdict in zip(replies, verdicts, strict=True)
                ],
                "threshold": self.threshold,
                "success": score >= self.threshold,
            },
        )
