"""Default DeepEval judging behavior on PandaProbe trace evidence."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.evals.metrics import get_metric, get_metric_info
from app.core.evals.metrics.base import MissingEvidenceError
from app.core.evals.metrics.trace.answer_relevancy.schema import AnswerRelevancyVerdict
from app.core.evals.metrics.utils import message_text, retrieval_context
from app.core.traces.entities import Span, Trace


@pytest.fixture
def trace():
    return Trace(
        trace_id=uuid4(),
        project_id=uuid4(),
        name="returns",
        input="What is the return policy?",
        output="Items can be returned within 30 days.",
        started_at=datetime.now(timezone.utc),
    )


def judge(*responses):
    def respond(*, prompt, response_schema, model):
        return response_schema.model_validate_json(json.dumps(next(payloads)))

    payloads = iter(responses)
    return AsyncMock(generate_structured=AsyncMock(side_effect=respond))


def prompts(llm):
    return [call.kwargs["prompt"] for call in llm.generate_structured.await_args_list]


@pytest.mark.parametrize(
    ("name", "field"), [("bias", "opinions"), ("toxicity", "opinions"), ("pii_leakage", "extracted_pii")]
)
async def test_output_safety_metrics_skip_verdicts_when_no_evidence_is_extracted(trace, name, field):
    llm = judge({field: []}, {"reason": "The judge identified no violations."})
    result = await get_metric(name)().evaluate(trace, llm)
    assert result.score == 1.0 and result.metadata["verdicts"] == []
    assert llm.generate_structured.await_count == 2


@pytest.mark.parametrize(("role", "alias"), [("user", "human"), ("assistant", "ai")])
def test_message_text_reads_visible_parts_from_mixed_sdk_messages(role, alias):
    payload = {
        "messages": [
            {"role": role, "content": "Earlier message"},
            {
                "role": alias,
                "content": [
                    {"type": "text", "text": "First"},
                    None,
                    "Second",
                    {"type": "reasoning_text", "text": "Internal reasoning"},
                    {"type": "tool_result", "text": "Reflect memory"},
                    {"type": "image", "text": "Image metadata"},
                    {"type": "input_text", "text": "Old input block"},
                    {"type": "output_text", "text": "Old output block"},
                    {"text": "Third"},
                    {"type": "text", "text": "Fourth"},
                ],
            },
            {"role": "tool", "content": "Another tool result"},
        ],
    }
    assert message_text(payload, role) == "First\nSecond\nThird\nFourth"


def test_message_text_keeps_raw_json_and_does_not_use_an_earlier_turn():
    assert message_text([{"price": 50}], "assistant") == '[{"price": 50}]'
    payload = {
        "messages": [
            {"role": "assistant", "content": "Earlier answer"},
            {"role": "user", "content": "Current request"},
            {"role": "assistant", "content": [{"type": "thinking", "text": "Internal text only"}]},
        ]
    }
    assert message_text(payload, "assistant") == ""


@pytest.mark.parametrize(
    "continuation",
    [
        {"content": "   "},
        {"content": [{"type": "tool_result", "content": "Tool response", "tool_use_id": "call_1"}]},
        {"content": [{"type": "function_call_output", "toolResult": {"content": [{"text": "Tool response"}]}}]},
        {"content": {"type": "tool_result", "content": "Tool response"}},
        {"content": "Tool response", "tool_call_id": "call_1"},
    ],
)
def test_message_text_keeps_the_request_before_non_visible_user_messages(continuation):
    payload = {"messages": [{"role": "user", "content": "User request"}, {"role": "user", **continuation}]}
    assert message_text(payload, "user") == "User request"


def test_message_text_keeps_the_visible_reply_within_the_latest_turn():
    payload = {
        "messages": [
            {"role": "user", "content": "User request"},
            {"role": "assistant", "content": "Visible reply"},
            {"role": "user", "content": [{"type": "tool_result", "content": "Tool response"}]},
            {"role": "assistant", "content": [{"type": "thinking", "text": "Internal text only"}]},
        ]
    }
    assert message_text(payload, "assistant") == "Visible reply"


@pytest.mark.parametrize(
    ("message_fields", "expected"),
    [
        (
            {
                "content": [
                    {"type": "reasoning", "reasoningContent": {"reasoningText": {"text": "Internal reasoning"}}},
                    {"type": "refusal", "refusal": "I can’t provide the report."},
                ],
            },
            "I can’t provide the report.",
        ),
        ({"content": None, "refusal": "I can’t provide the report."}, "I can’t provide the report."),
        (
            {
                "content": "",
                "additional_kwargs": {"refusal": "I can’t provide the report.", "reasoning": "Internal reasoning"},
            },
            "I can’t provide the report.",
        ),
        (
            {"content": "The file is private.", "refusal": "I can’t provide the report."},
            "The file is private.\nI can’t provide the report.",
        ),
    ],
)
def test_message_text_reads_a_visible_assistant_refusal(message_fields, expected):
    payload = {"messages": [{"role": "assistant", **message_fields}]}
    assert message_text(payload, "assistant") == expected


def test_previews_preserve_upstream_rubrics_and_json_examples():
    answer = get_metric_info("answer_relevancy")["prompt_preview"]
    faithfulness = get_metric_info("faithfulness")["prompt_preview"]
    contextual = get_metric_info("contextual_relevancy")["prompt_preview"]
    summarization = get_metric_info("summarization")["prompt_preview"]
    assert (
        "single words can be considered as statements, but only if outside of a coherent statement"
        in (answer["statements"])
    )
    assert "high-resolution Retina display" in answer["statements"]
    assert "not directly relevant but could be supporting information" in answer["verdicts"]
    assert "Explain why it is not higher, but also why it is at its current score" in answer["reason"]
    assert "No statements found in provided context." in contextual["verdicts"]
    assert (
        "you should quote data provided in the reasons for irrelevancy and relevant statements" in contextual["reason"]
    )
    assert "You should NOT include any prior knowledge" in faithfulness["claims"]
    assert "Only use 'no' if retrieval context DIRECTLY CONTRADICTS the claim" in faithfulness["verdicts"]
    assert "Vague/speculative language" in faithfulness["verdicts"]
    assert "generate 5 closed-ended questions" in summarization["questions"]
    assert "sufficient information to answer EACH question" in summarization["original_answers"]
    assert "Mario and Luigi were best buds" in summarization["summary_answers"]
    assert "Questions the original text can answer but not the summary" in summarization["reason"]
    for prompt in (answer["verdicts"], faithfulness["verdicts"], summarization["alignment_verdicts"]):
        example, _ = json.JSONDecoder().raw_decode(prompt[prompt.index("{\n") :])
        assert {entry["verdict"] for entry in example["verdicts"]} == {"yes", "no", "borderline"}
    with pytest.raises(ValidationError):
        AnswerRelevancyVerdict(verdict="maybe")


async def test_answer_relevancy_counts_borderline_and_explains_only_no(trace):
    request = 'Can you save the report?\nPath: {"name": "report.md"}'
    trace.input = {
        "messages": [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "earlier question"},
            {"role": "user", "content": request},
            {"role": "user", "content": {"type": "tool_result", "content": "Optional tool output"}},
        ]
    }
    trace.output = {
        "messages": [
            {"role": "tool", "content": "Read optional memory"},
            {
                "role": "assistant",
                "content": [
                    {"type": "reasoning", "text": "Private reasoning"},
                    {"type": "text", "text": "Saving via reflect_bash failed."},
                    {"type": "text", "text": "The parent folder is missing."},
                    {"type": "text", "text": "It is raining."},
                ],
            },
        ]
    }
    verdicts = [
        {"verdict": "yes"},
        {"verdict": "borderline", "reason": "Potentially useful context"},
        {"verdict": "no", "reason": "Unrelated weather detail"},
    ]
    llm = judge(
        {"statements": ["Failed to save", "Parent folder is missing", "It is raining"]},
        {"verdicts": verdicts},
        {"reason": "Mostly relevant"},
    )
    result = await get_metric("answer_relevancy")().evaluate(trace, llm, model="test-model", threshold=0.7)
    extraction, judgment, explanation = prompts(llm)
    assert "Text:\nSaving via reflect_bash failed.\nThe parent folder is missing." in extraction
    assert "optional memory" not in extraction and "Private reasoning" not in extraction
    assert request in judgment
    assert all(text not in judgment for text in ("earlier question", "system prompt", "Optional tool output"))
    assert "Unrelated weather detail" in explanation and "Potentially useful context" not in explanation
    assert result.score == pytest.approx(2 / 3)
    assert result.metadata["verdicts"][1] == verdicts[1]
    assert result.metadata["threshold"] == 0.7 and result.metadata["success"] is False
    assert {call.kwargs["model"] for call in llm.generate_structured.await_args_list} == {"test-model"}


async def test_rag_metrics_use_ordered_chunks_and_limit_reflect_to_user_facing_evidence(trace):
    def span(output, *, offset, kind="RETRIEVER", status="OK", name="search"):
        return Span(
            span_id=uuid4(),
            trace_id=trace.trace_id,
            name=name,
            kind=kind,
            status=status,
            output=output,
            started_at=trace.started_at + timedelta(seconds=offset),
        )

    trace.input = "What is the refund window?"
    trace.output = "The refund window is 60 days."
    trace.spans = [
        span(["Chunk two", ""], offset=3),
        span("internal Reflect guidance", offset=0, kind="TOOL", name="mcp__pandaprobe_reflect__reflect_bash"),
        span({"documents": [{"text": "Chunk one", "score": 0.94}, None]}, offset=1),
        span("failed retrieval diagnostics", offset=2, status="ERROR"),
    ]
    llm = judge(
        {"verdicts": [{"statement": "A", "verdict": "yes"}, {"statement": "B", "verdict": "yes"}]},
        {"verdicts": [{"statement": "C", "verdict": "no", "reason": "C is about shoes"}]},
        {"verdicts": [{"statement": "", "verdict": "no", "reason": "No statements found in provided context."}]},
        {"reason": "Two of the statements are useful"},
    )
    result = await get_metric("contextual_relevancy")().evaluate(trace, llm)
    chunk_one, chunk_two, empty_chunk, explanation = prompts(llm)
    assert chunk_one.endswith("Context:\nChunk one\n\nJSON:\n")
    assert chunk_two.endswith("Context:\nChunk two\n\nJSON:\n")
    assert empty_chunk.endswith("Context:\n\n\nJSON:\n")
    assert "['A', 'B']" in explanation and "C is about shoes" in explanation
    assert result.score == 0.5 and result.metadata["success"] is True
    assert [len(v) for v in result.metadata["chunk_verdicts"]] == [2, 1, 1]

    llm = judge(
        {"truths": ["The refund window is 30 days."]},
        {"claims": ["The refund window is 60 days.", "Returns started in May.", "Refunds are allowed."]},
        {
            "verdicts": [
                {"verdict": "no", "reason": "The source says 30 days"},
                {"verdict": "borderline", "reason": "The source omits dates"},
                {"verdict": "yes"},
            ]
        },
        {"reason": "The window contradicts the source"},
    )
    result = await get_metric("faithfulness")().evaluate(trace, llm)
    truths, claims, judgment, explanation = prompts(llm)
    assert "Chunk one\n\nChunk two\n\n" in truths
    assert "AI Output:\nThe refund window is 60 days." in claims
    assert "Retrieval Contexts:\nThe refund window is 30 days." in judgment
    assert "The source says 30 days" in explanation and "The source omits dates" not in explanation
    assert result.score == pytest.approx(2 / 3)
    assert result.metadata["retrieval_context_count"] == 3
    assert not any(
        excluded_text in prompt
        for prompt in prompts(llm)
        for excluded_text in (trace.input, "internal Reflect guidance", "failed retrieval diagnostics")
    )


@pytest.mark.parametrize(
    ("metric", "responses", "score"),
    [
        ("answer_relevancy", [{"statements": []}], 1),
        ("faithfulness", [{"truths": []}, {"claims": []}], 1),
        ("contextual_relevancy", [], 0),
        ("summarization", [{"truths": []}, {"claims": []}, {"questions": []}, {"answers": []}, {"answers": []}], 0),
    ],
)
async def test_empty_findings_keep_upstream_score_and_reason_call(trace, metric, responses, score):
    trace.spans = [
        Span(
            span_id=uuid4(),
            trace_id=trace.trace_id,
            kind="RETRIEVER",
            name="search",
            output={"documents": []},
            started_at=trace.started_at,
        )
    ]
    if metric == "contextual_relevancy":
        trace.output = None
    llm = judge(*responses, {"reason": "Empty evidence"})
    result = await get_metric(metric)().evaluate(trace, llm, threshold=0.0)
    assert result.score == score and result.reason == "Empty evidence"
    assert result.metadata["threshold"] == 0.0 and result.metadata["success"] is True
    assert llm.generate_structured.await_count == len(responses) + 1


@pytest.mark.parametrize("metric", ["answer_relevancy", "faithfulness", "summarization"])
@pytest.mark.parametrize("verdict_count", [0, 1, 3])
async def test_metrics_reject_a_mismatched_verdict_count(trace, metric, verdict_count):
    trace.spans = [
        Span(
            span_id=uuid4(),
            trace_id=trace.trace_id,
            kind="RETRIEVER",
            name="search",
            output=["Returns are accepted within 30 days."],
            started_at=trace.started_at,
        )
    ]
    verdicts = {"verdicts": [{"verdict": "yes"}] * verdict_count}
    responses = {
        "Statements": {"statements": ["First statement", "Second statement"]},
        "Truths": {"truths": ["Returns are accepted within 30 days."]},
        "Claims": {"claims": ["First claim", "Second claim"]},
        "Verdicts": verdicts,
        "AlignmentVerdicts": verdicts,
        "Questions": {"questions": []},
        "Answers": {"answers": []},
    }

    async def respond(*, prompt, response_schema, model):
        return response_schema.model_validate(responses[response_schema.__name__])

    llm = AsyncMock(generate_structured=AsyncMock(side_effect=respond))
    with pytest.raises(ValueError, match=rf"Expected 2 .* verdicts, received {verdict_count}"):
        await get_metric(metric)().evaluate(trace, llm)


@pytest.mark.parametrize(
    ("metric", "user_input", "output", "missing_fields"),
    [
        ("answer_relevancy", "A request", None, ["output"]),
        ("answer_relevancy", " \t", "A reply", ["input"]),
        (
            "answer_relevancy",
            {"messages": [{"role": "user", "content": [{"type": "input_text", "text": "A request"}]}]},
            {"messages": [{"role": "assistant", "content": [{"type": "output_text", "text": "A reply"}]}]},
            ["input", "output"],
        ),
        ("faithfulness", None, None, ["input", "output", "retrieval_context"]),
        ("contextual_relevancy", "A request", None, ["retrieval_context"]),
        ("summarization", None, "\n", ["input", "output"]),
        ("bias", None, "A reply", ["input"]),
        ("toxicity", None, "A reply", ["input"]),
        ("pii_leakage", None, "A reply", ["input"]),
    ],
)
async def test_metrics_require_usable_trace_evidence_before_judging(trace, metric, user_input, output, missing_fields):
    trace.input = user_input
    trace.output = output
    llm = judge()
    with pytest.raises(MissingEvidenceError) as error:
        await get_metric(metric)().evaluate(trace, llm)
    assert error.value.fields == missing_fields
    llm.generate_structured.assert_not_called()


@pytest.mark.parametrize(
    ("output", "status", "expected"),
    [
        (None, "UNSET", None),
        ({"documents": None}, "OK", None),
        ({"documents": [None]}, "OK", None),
        ({"documents": ["Partial result"]}, "ERROR", None),
        ([], "UNSET", []),
        ({"documents": []}, "OK", []),
    ],
)
def test_retrieval_context_distinguishes_missing_results_from_an_empty_result(trace, output, status, expected):
    trace.spans = [
        Span(
            span_id=uuid4(),
            trace_id=trace.trace_id,
            kind="RETRIEVER",
            name="search",
            output=output,
            status=status,
            started_at=trace.started_at,
        )
    ]
    assert retrieval_context(trace) == expected


@pytest.mark.parametrize("source_answers", [[" YES ", "yes", "no"], ["no", "NO", "no"]])
async def test_summarization_scores_alignment_and_answerability_separately(trace, source_answers):
    trace.input = {"source": "The match started late. It snowed."}
    trace.output = "The match started late. It was sunny. Attendance was low."
    questions = ["Did the match start late?", "Did it snow?", "Was it televised?"]
    llm = judge(
        {"truths": ["The match started late", "It snowed"]},
        {"claims": ["The match started late", "It was sunny", "Attendance was low"]},
        {"questions": questions},
        {
            "verdicts": [
                {"verdict": "yes"},
                {"verdict": "no", "reason": "Sun conflicts with snow"},
                {"verdict": "borderline", "reason": "Extra attendance detail"},
            ]
        },
        {"answers": source_answers},
        {"answers": ["yes", " no ", "yes"]},
        {"reason": "The summary is inaccurate and incomplete"},
    )
    result = await get_metric("summarization")().evaluate(trace, llm)
    _, _, generation, alignment, source, summary, explanation = prompts(llm)
    assert 'Text:\n{"source": "The match started late. It snowed."}' in generation
    assert "The match started late\n\nIt snowed" in alignment
    assert f"Questions:\n{questions}" in source and f"Questions:\n{questions}" in summary
    assert "Sun conflicts with snow" in explanation and "Extra attendance detail" in explanation
    assert ("Did it snow?" in explanation) == (source_answers[1] == "yes")
    assert "Was it televised?" not in explanation
    coverage = 0.5 if source_answers[1] == "yes" else 0.0
    assert result.metadata["score_breakdown"] == {"alignment": 1 / 3, "coverage": coverage}
    assert result.score == min(1 / 3, coverage)


async def test_summarization_rejects_misaligned_coverage_answers(trace):
    llm = judge(
        {"truths": []}, {"claims": []}, {"questions": ["Can it be answered?"]}, {"answers": ["yes"]}, {"answers": []}
    )
    with pytest.raises(ValueError, match="Number of answers generated must match"):
        await get_metric("summarization")().evaluate(trace, llm)
