"""Evaluate how many user intentions the conversation satisfied."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from app.core.evals.metrics import register_session_metric
from app.core.evals.metrics.base import BaseSessionMetric, MetricResult
from app.core.evals.metrics.session.conversation import conversation_turns
from app.core.evals.metrics.session.conversation_completeness.schema import (
    ConversationCompletenessScoreReason,
    ConversationCompletenessVerdict,
    UserIntentions,
)
from app.core.evals.metrics.session.conversation_completeness.template import ConversationCompletenessTemplate

if TYPE_CHECKING:
    from app.core.traces.entities import Trace
    from app.infrastructure.llm.engine import LLMEngine


@register_session_metric("conversation_completeness")
class ConversationCompletenessMetric(BaseSessionMetric):
    """Extract user intentions and judge them against the full conversation."""

    name = "conversation_completeness"
    description = "Evaluates which user intentions were satisfied by the end of the recorded conversation."
    requires_trace_signals = False

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Render sample judge prompts."""
        return ConversationCompletenessTemplate.get_prompt_preview()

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
        """Judge which recorded requests the assistant resolved."""
        turns = conversation_turns(traces)
        extraction = await llm.generate_structured(
            prompt=ConversationCompletenessTemplate.extract_user_intentions(turns),
            response_schema=UserIntentions,
            model=model,
        )
        verdicts = await asyncio.gather(
            *(
                llm.generate_structured(
                    prompt=ConversationCompletenessTemplate.generate_verdicts(turns, intention),
                    response_schema=ConversationCompletenessVerdict,
                    model=model,
                )
                for intention in extraction.intentions
            )
        )
        score = sum(verdict.verdict == "yes" for verdict in verdicts) / len(verdicts) if verdicts else 1.0
        incompletenesses = [verdict.reason for verdict in verdicts if verdict.verdict == "no"]
        reason = await llm.generate_structured(
            prompt=ConversationCompletenessTemplate.generate_reason(extraction.intentions, incompletenesses, score),
            response_schema=ConversationCompletenessScoreReason,
            model=model,
        )
        return MetricResult(
            score=score,
            reason=reason.reason,
            metadata={
                "turn_count": len(turns),
                "intentions": extraction.intentions,
                "verdicts": [verdict.model_dump() for verdict in verdicts],
                "threshold": self.threshold,
                "success": score >= self.threshold,
            },
        )
