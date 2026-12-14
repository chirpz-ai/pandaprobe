"""Score the relevance of statements in the final answer to the user input."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.evals.metrics import register_metric
from app.core.evals.metrics.base import BaseMetric, MetricResult
from app.core.evals.metrics.trace.answer_relevancy.schema import AnswerRelevancyReason, Statements, Verdicts
from app.core.evals.metrics.trace.answer_relevancy.template import AnswerRelevancyTemplate
from app.core.evals.metrics.utils import message_text, require_evidence

if TYPE_CHECKING:
    from app.core.traces.entities import Trace
    from app.infrastructure.llm.engine import LLMEngine


@register_metric("answer_relevancy")
class AnswerRelevancyMetric(BaseMetric):
    """Measure how much of the answer addresses the input."""

    name = "answer_relevancy"
    description = "Evaluates how relevant the final answer's statements are to the user input."

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Return example prompts for the judge stages."""
        return AnswerRelevancyTemplate.get_prompt_preview()

    async def evaluate(
        self,
        trace: Trace,
        llm: LLMEngine,
        *,
        threshold: float | None = None,
        model: str | None = None,
        session_traces: list[Trace] | None = None,
    ) -> MetricResult:
        """Extract statements, judge their relevance, and explain the score."""
        effective_threshold = self.threshold if threshold is None else threshold
        user_input = message_text(trace.input, "user")
        actual_output = message_text(trace.output, "assistant")
        require_evidence(input=user_input, output=actual_output)
        extraction = await llm.generate_structured(
            prompt=AnswerRelevancyTemplate.generate_statements(actual_output), response_schema=Statements, model=model
        )
        statements = extraction.statements

        verdicts = []
        if statements:
            judgment = await llm.generate_structured(
                prompt=AnswerRelevancyTemplate.generate_verdicts(user_input, statements),
                response_schema=Verdicts,
                model=model,
            )
            verdicts = judgment.verdicts
            if len(verdicts) != len(statements):
                raise ValueError(f"Expected {len(statements)} answer relevancy verdicts, received {len(verdicts)}.")

        relevant_count = sum(v.verdict in ("yes", "borderline") for v in verdicts)
        score = relevant_count / len(verdicts) if verdicts else 1.0
        irrelevant_statements = [v.reason for v in verdicts if v.verdict == "no"]
        reason = await llm.generate_structured(
            prompt=AnswerRelevancyTemplate.generate_reason(user_input, irrelevant_statements, score),
            response_schema=AnswerRelevancyReason,
            model=model,
        )
        return MetricResult(
            score=score,
            reason=reason.reason,
            metadata={
                "statements": statements,
                "verdicts": [v.model_dump() for v in verdicts],
                "threshold": effective_threshold,
                "success": score >= effective_threshold,
            },
        )
