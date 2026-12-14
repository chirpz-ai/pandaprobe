"""Conversation judges retain chronological user-visible evidence."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.evals.metrics import get_session_metric
from app.core.evals.metrics.base import MissingEvidenceError
from app.core.evals.metrics.session.conversation import conversation_turns
from app.core.traces.entities import Trace
from app.registry.constants import TraceStatus


def make_trace(index, user, reply, *, status=TraceStatus.COMPLETED, metadata=None):
    return Trace(
        trace_id=uuid4(),
        project_id=uuid4(),
        name="support chat",
        status=status,
        input=user,
        output=reply,
        metadata=metadata or {},
        started_at=datetime(2026, 12, 10, tzinfo=timezone.utc) + timedelta(minutes=index),
    )


def test_conversation_uses_newest_messages_and_retains_unanswered_requests():
    earlier = make_trace(0, "Can I return it?", "Yes, within 30 days.")
    later = make_trace(
        1,
        {
            "messages": [
                {"role": "user", "content": "Can I return it?"},
                {"role": "human", "content": "And shipping?"},
                {"role": "user", "content": [{"type": "tool_result", "content": "Shipping search result"}]},
            ]
        },
        {"messages": [{"role": "assistant", "refusal": "I cannot confirm the shipping policy."}]},
        status=TraceStatus.ERROR,
    )
    unanswered = make_trace(2, "Can you look it up?", None, status=TraceStatus.ERROR)
    internal = make_trace(
        3, "Reflect on this error", "I will learn.", metadata={"pandaprobe.reflect": {"role": "reflection"}}
    )
    pending = make_trace(4, "Still running", None, status=TraceStatus.RUNNING)
    assert conversation_turns([pending, later, internal, earlier, unanswered]) == [
        {"role": "user", "content": "Can I return it?"},
        {"role": "assistant", "content": "Yes, within 30 days."},
        {"role": "user", "content": "And shipping?"},
        {"role": "assistant", "content": "I cannot confirm the shipping policy."},
        {"role": "user", "content": "Can you look it up?"},
    ]


async def test_turn_relevancy_uses_ten_interactions_and_one_verdict_per_reply():
    traces = [make_trace(index, f"question_{index}", f"reply_{index}") for index in range(11)]
    traces.append(make_trace(11, "unanswered", None, status=TraceStatus.ERROR))
    llm = AsyncMock()

    async def respond(*, prompt, response_schema, model):
        if response_schema.__name__ == "TurnRelevancyScoreReason":
            assert "'message number': '11'" in prompt
            return response_schema(reason="The last reply was off-topic.")
        if "reply_10" in prompt:
            assert "reply_0'" not in prompt and "reply_1'" in prompt and "unanswered" not in prompt
            return response_schema(verdict="no", reason="Off-topic")
        return response_schema(verdict="yes")

    llm.generate_structured.side_effect = respond
    result = await get_session_metric("turn_relevancy")().evaluate("sid", traces, llm)
    assert result.score == 10 / 11
    assert result.metadata["verdicts"][-1]["turn_index"] == 22
    assert llm.generate_structured.await_count == 12


async def test_knowledge_retention_passes_only_facts_known_at_each_reply():
    traces = [
        make_trace(0, "My budget is $500.", "Understood."),
        make_trace(1, "I also need parking.", "Parking is available."),
    ]
    llm = AsyncMock()

    async def respond(*, prompt, response_schema, model):
        name = response_schema.__name__
        if name == "Knowledge":
            return response_schema(
                data={"Parking": "required"} if "I also need parking." in prompt else {"Budget": "$500"}
            )
        if name == "KnowledgeRetentionScoreReason":
            assert "The reply ignored the budget." in prompt
            return response_schema(reason="The agent forgot the budget on the second reply.")
        if "LLM message:\nUnderstood." in prompt:
            assert "'Parking': 'required'" not in prompt
            return response_schema(verdict="no")
        assert "'Budget': '$500'" in prompt and "'Parking': 'required'" in prompt
        return response_schema(verdict="yes", reason="The reply ignored the budget.")

    llm.generate_structured.side_effect = respond
    result = await get_session_metric("knowledge_retention")().evaluate("sid", traces, llm)
    assert result.score == 0.5
    assert [verdict["turn_index"] for verdict in result.metadata["verdicts"]] == [2, 4]
    assert llm.generate_structured.await_count == 5


async def test_knowledge_retention_tells_the_verdict_judge_to_apply_corrections_in_order():
    traces = [
        make_trace(0, "My budget is $500 and I need parking.", "I will stay within $500 and check parking."),
        make_trace(1, "Correction, I can spend $800.", "I found an option for $750 with parking."),
        make_trace(2, "Any other options?", "Here's another option for $780 with parking."),
    ]
    initial = {"Budget": "$500", "Parking": "required"}
    correction = {"Spending limit": "$800"}
    extractions = iter([initial, correction, None])
    observed_knowledge = []

    async def respond(*, prompt, response_schema, model):
        if response_schema.__name__ == "Knowledge":
            return response_schema(data=next(extractions))
        if response_schema.__name__ == "KnowledgeRetentionVerdict":
            assert "When a later user entry corrects an earlier fact or constraint, use the latest value" in prompt
            evidence = prompt.rsplit("Previous Knowledge:\n", 1)[-1]
            observed_knowledge.append(evidence.split("\n", 1)[0])
            return response_schema(verdict="no")
        return response_schema(reason="The replies respected the current constraints.")

    llm = AsyncMock(generate_structured=AsyncMock(side_effect=respond))
    result = await get_session_metric("knowledge_retention")().evaluate("sid", traces, llm)
    assert observed_knowledge == [str([initial]), str([initial, correction]), str([initial, correction])]
    assert result.score == 1.0
    assert result.metadata["knowledge"] == [{"turn_index": 1, "data": initial}, {"turn_index": 3, "data": correction}]


@pytest.mark.parametrize("metric", ["turn_relevancy", "knowledge_retention", "conversation_completeness"])
async def test_conversation_judges_require_a_recorded_reply(metric):
    llm = AsyncMock()
    with pytest.raises(MissingEvidenceError) as error:
        await get_session_metric(metric)().evaluate("sid", [make_trace(0, "Please help", None)], llm)
    assert error.value.fields == ["conversation_turns"]
    llm.generate_structured.assert_not_called()
