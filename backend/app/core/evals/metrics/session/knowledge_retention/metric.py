"""Evaluate whether the assistant retains facts supplied earlier in the session."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.evals.metrics import register_session_metric
from app.core.evals.metrics.base import BaseSessionMetric, MetricResult
from app.core.evals.metrics.session.conversation import conversation_turns
from app.core.evals.metrics.session.knowledge_retention.schema import (
    Knowledge,
    KnowledgeRetentionScoreReason,
    KnowledgeRetentionVerdict,
)
from app.core.evals.metrics.session.knowledge_retention.template import KnowledgeRetentionTemplate

if TYPE_CHECKING:
    from app.core.traces.entities import Trace
    from app.infrastructure.llm.engine import LLMEngine


@register_session_metric("knowledge_retention")
class KnowledgeRetentionMetric(BaseSessionMetric):
    """Extract user facts and check each later reply for knowledge loss."""

    name = "knowledge_retention"
    description = "Evaluates whether assistant replies remember facts and constraints established by the user."
    requires_trace_signals = False

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Render sample judge prompts."""
        return KnowledgeRetentionTemplate.get_prompt_preview()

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
        """Compare each assistant reply with facts available at that turn."""
        turns = conversation_turns(traces)
        knowledge: dict[int, dict[str, str | list[str]]] = {}
        for index, turn in enumerate(turns):
            if turn["role"] == "user":
                extracted = await llm.generate_structured(
                    prompt=KnowledgeRetentionTemplate.extract_data(turns[:index], turn["content"]),
                    response_schema=Knowledge,
                    model=model,
                )
                if extracted.data:
                    knowledge[index] = extracted.data

        verdicts: dict[int, KnowledgeRetentionVerdict] = {}
        for index, turn in enumerate(turns):
            if turn["role"] != "assistant":
                continue
            prior_knowledge = [facts for turn_index, facts in knowledge.items() if turn_index < index]
            if prior_knowledge:
                verdicts[index] = await llm.generate_structured(
                    prompt=KnowledgeRetentionTemplate.generate_verdict(turn["content"], prior_knowledge),
                    response_schema=KnowledgeRetentionVerdict,
                    model=model,
                )

        score = sum(verdict.verdict == "no" for verdict in verdicts.values()) / len(verdicts) if verdicts else 1.0
        attritions = [verdict.reason for verdict in verdicts.values() if verdict.verdict == "yes"]
        reason = await llm.generate_structured(
            prompt=KnowledgeRetentionTemplate.generate_reason(attritions, score),
            response_schema=KnowledgeRetentionScoreReason,
            model=model,
        )
        return MetricResult(
            score=score,
            reason=reason.reason,
            metadata={
                "turn_count": len(turns),
                "knowledge": [{"turn_index": index + 1, "data": facts} for index, facts in knowledge.items()],
                "verdicts": [{"turn_index": index + 1, **verdict.model_dump()} for index, verdict in verdicts.items()],
                "threshold": self.threshold,
                "success": score >= self.threshold,
            },
        )
