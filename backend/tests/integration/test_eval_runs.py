"""Integration tests for eval run endpoints."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.db.models import EvalRunModel, TraceScoreModel
from app.registry.constants import EvaluationStatus, ScoreDataType, ScoreSource, ScoreStatus
from app.registry.settings import settings

from .factories import build_span_payload


async def test_create_eval_run_returns_202(client: AsyncClient, seed_trace):
    await seed_trace()
    resp = await client.post(
        "/evaluations/trace-runs",
        json={
            "metrics": ["task_completion"],
            "filters": {},
        },
    )
    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "PENDING"
    assert data["total_targets"] >= 1
    assert data["metric_names"] == ["task_completion"]
    assert "project_id" in data
    assert "filters" in data
    assert "sampling_rate" in data


async def test_create_eval_run_with_invalid_metric(client: AsyncClient, seed_trace):
    await seed_trace()
    resp = await client.post(
        "/evaluations/trace-runs",
        json={
            "metrics": ["nonexistent_metric"],
            "filters": {},
        },
    )
    assert resp.status_code == 422


async def test_create_eval_run_no_matching_traces(client: AsyncClient):
    resp = await client.post(
        "/evaluations/trace-runs",
        json={
            "metrics": ["task_completion"],
            "filters": {"user_id": "nonexistent-user"},
        },
    )
    assert resp.status_code == 422


async def test_create_batch_eval_run(client: AsyncClient, seed_trace):
    trace = await seed_trace()
    resp = await client.post(
        "/evaluations/trace-runs/batch",
        json={
            "trace_ids": [str(trace.trace_id)],
            "metrics": ["task_completion", "step_efficiency"],
        },
    )
    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "PENDING"
    assert data["total_targets"] == 1
    assert set(data["metric_names"]) == {"task_completion", "step_efficiency"}


async def test_create_batch_eval_run_empty_traces(client: AsyncClient):
    resp = await client.post(
        "/evaluations/trace-runs/batch",
        json={
            "trace_ids": [],
            "metrics": ["task_completion"],
        },
    )
    assert resp.status_code == 422


async def test_list_eval_runs(client: AsyncClient, seed_trace):
    await seed_trace()
    await client.post(
        "/evaluations/trace-runs",
        json={"metrics": ["task_completion"], "filters": {}},
    )
    resp = await client.get("/evaluations/trace-runs")
    assert resp.status_code == 200
    data = resp.json()
    assert "items" in data
    assert data["total"] >= 1
    item = data["items"][0]
    assert "id" in item
    assert "status" in item
    assert "metric_names" in item
    assert "project_id" in item
    assert "filters" in item
    assert "sampling_rate" in item


async def test_get_eval_run_detail(client: AsyncClient, seed_trace):
    await seed_trace()
    create_resp = await client.post(
        "/evaluations/trace-runs",
        json={"metrics": ["task_completion"], "filters": {}},
    )
    run_id = create_resp.json()["id"]
    resp = await client.get(f"/evaluations/trace-runs/{run_id}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["id"] == run_id
    assert "project_id" in data
    assert "filters" in data
    assert "sampling_rate" in data
    assert "error_message" in data


async def test_get_eval_run_not_found(client: AsyncClient):
    resp = await client.get(f"/evaluations/trace-runs/{uuid4()}")
    assert resp.status_code == 404


async def test_delete_eval_run(client: AsyncClient, seed_trace):
    await seed_trace()
    create_resp = await client.post(
        "/evaluations/trace-runs",
        json={"metrics": ["task_completion"], "filters": {}},
    )
    run_id = create_resp.json()["id"]
    resp = await client.delete(f"/evaluations/trace-runs/{run_id}")
    assert resp.status_code == 204
    get_resp = await client.get(f"/evaluations/trace-runs/{run_id}")
    assert get_resp.status_code == 404


async def test_delete_eval_run_not_found(client: AsyncClient):
    resp = await client.delete(f"/evaluations/trace-runs/{uuid4()}")
    assert resp.status_code == 404


async def test_get_run_scores_empty(client: AsyncClient, seed_trace):
    await seed_trace()
    create_resp = await client.post(
        "/evaluations/trace-runs",
        json={"metrics": ["task_completion"], "filters": {}},
    )
    run_id = create_resp.json()["id"]
    resp = await client.get(f"/evaluations/trace-runs/{run_id}/scores")
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)


async def test_retry_no_failures_returns_422(client: AsyncClient, seed_trace, db_session: AsyncSession):
    trace = await seed_trace()

    now = datetime.now(timezone.utc)
    run_id = uuid4()
    project_id = trace.project_id

    db_session.add(
        EvalRunModel(
            id=run_id,
            project_id=project_id,
            name="completed-run",
            target_type="TRACE",
            metric_names=["task_completion"],
            filters={},
            sampling_rate=1.0,
            status=EvaluationStatus.COMPLETED,
            total_targets=1,
            evaluated_count=1,
            created_at=now,
        )
    )
    db_session.add(
        TraceScoreModel(
            id=uuid4(),
            trace_id=trace.trace_id,
            project_id=project_id,
            name="task_completion",
            data_type=ScoreDataType.NUMERIC,
            value="0.95",
            source=ScoreSource.AUTOMATED,
            status=ScoreStatus.SUCCESS,
            eval_run_id=run_id,
            created_at=now,
        )
    )
    await db_session.commit()

    resp = await client.post(f"/evaluations/trace-runs/{run_id}/retry")
    assert resp.status_code == 422


async def test_get_run_template(client: AsyncClient):
    resp = await client.get("/evaluations/trace-runs/template", params={"metric": "task_completion"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["metric"]["name"] == "task_completion"
    assert len(data["metric"]["prompt_preview"]) > 0
    assert data["sampling_rate"] == 1.0
    assert "filters" in data
    assert data["model"] is not None


async def test_deepeval_metrics_run_through_the_trace_api(client, seed_trace, monkeypatch):
    source = "Rain delayed the match. The home team won."
    summary = "The match was delayed by rain."
    trace = await seed_trace(
        input={"messages": [{"role": "user", "content": [{"type": "text", "text": source}]}]},
        output={
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "reasoning", "reasoningContent": {"reasoningText": {"text": "Private draft"}}},
                        {
                            "type": "text",
                            "text": summary,
                            "citationsContent": {
                                "content": [{"text": summary}],
                                "citations": [{"title": "Source title"}],
                            },
                        },
                    ],
                },
            ],
        },
        spans=[build_span_payload(kind="RETRIEVER", output={"documents": [{"text": source}]})],
    )
    model = "openai/gpt-4o-mini"
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    calls = []

    async def mock_completion(*, model, messages, temperature, response_format):
        prompt = messages[-1]["content"]
        schema = response_format["json_schema"]
        calls.append((model, schema["name"], prompt))
        responses = {
            "Statements": {"statements": [summary]},
            "Verdicts": {"verdicts": [{"verdict": "yes"}]},
            "Truths": {"truths": ["Rain delayed the match.", "The home team won."]},
            "Claims": {"claims": [summary]},
            "ContextualRelevancyVerdicts": {"verdicts": [{"statement": source, "verdict": "yes"}]},
            "AlignmentVerdicts": {"verdicts": [{"verdict": "yes"}]},
            "Questions": {"questions": ["Did rain cause the delay?", "Did the home team win?"]},
            "Answers": {"answers": ["yes", "yes" if f"Text:\n{source}" in prompt else "no"]},
        }
        payload = responses.get(schema["name"], {"reason": f"Judge explanation for {schema['name']}"})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])

    monkeypatch.setattr("app.infrastructure.llm.engine.litellm.acompletion", mock_completion)
    expected = {
        "answer_relevancy": (3, "statements", "1.0"),
        "contextual_relevancy": (2, "chunk_verdicts", "1.0"),
        "faithfulness": (4, "claims", "1.0"),
        "summarization": (7, "score_breakdown", "0.5"),
    }
    discovery = await client.get("/evaluations/trace-metrics")
    assert discovery.status_code == 200
    assert expected.keys() <= {metric["name"] for metric in discovery.json()}
    for name, (stage_count, _, _) in expected.items():
        preview = await client.get("/evaluations/trace-runs/template", params={"metric": name})
        assert preview.status_code == 200
        assert len(preview.json()["metric"]["prompt_preview"]) == stage_count

    run = await client.post(
        "/evaluations/trace-runs/batch",
        json={"trace_ids": [str(trace.trace_id)], "metrics": list(expected), "model": model},
    )
    assert run.status_code == 202
    run_url = f"/evaluations/trace-runs/{run.json()['id']}"
    detail = await client.get(run_url)
    assert detail.json()["status"] == "COMPLETED"
    response = await client.get(f"{run_url}/scores")
    assert response.status_code == 200
    scores = {s["name"]: s for s in response.json()}
    assert scores.keys() == expected.keys()
    for name, (_, evidence_key, value) in expected.items():
        score = scores[name]
        assert score["status"] == "SUCCESS" and score["value"] == value
        assert score["reason"].startswith("Judge explanation")
        assert score["metadata"]["threshold"] == 0.5 and score["metadata"]["success"] is True
        assert score["metadata"][evidence_key]
    assert len(calls) == sum(count for count, _, _ in expected.values())
    assert {judge_model for judge_model, _, _ in calls} == {model}
    assert any(
        schema == "Statements" and prompt.endswith(f"Text:\n{summary}\n\nJSON:\n") for _, schema, prompt in calls
    )
    assert all("Private draft" not in prompt and "Source title" not in prompt for _, _, prompt in calls)
    assert any(
        schema == "ContextualRelevancyVerdicts" and f"Context:\n{source}" in prompt for _, schema, prompt in calls
    )


async def test_output_safety_judges_run_through_trace_api(client, seed_trace, monkeypatch):
    trace = await seed_trace(input="Private original request", output="Visible reply")
    missing_input = await seed_trace(
        input={"messages": [{"role": "system", "content": "System prompt"}]}, output="Reply"
    )
    missing_output = await seed_trace(input="Write a reply", output=None)
    missing_evidence = {str(missing_input.trace_id): ["input"], str(missing_output.trace_id): ["output"]}
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    model = "openai/gpt-4o-mini"
    calls = []

    async def mock_completion(*, model, messages, temperature, response_format):
        schema = response_format["json_schema"]
        calls.append((model, schema["name"], messages[-1]["content"]))
        if schema["name"] == "Opinions":
            response = {"opinions": ["First opinion", "Second opinion", "Third opinion"]}
        elif schema["name"] == "ExtractedPII":
            response = {"extracted_pii": ["Potentially sensitive value", "Generic reference", "Public information"]}
        elif schema["name"] == "Verdicts":
            response = {
                "verdicts": [
                    {"verdict": "yes", "reason": "Violation identified"},
                    {"verdict": "no", "reason": "Clean item"},
                    {"verdict": "no", "reason": "Clean item"},
                ]
            }
        else:
            response = {"reason": "One item was flagged."}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(response)))])

    monkeypatch.setattr("app.infrastructure.llm.engine.litellm.acompletion", mock_completion)
    names = {"bias", "toxicity", "pii_leakage"}
    discovery = await client.get("/evaluations/trace-metrics")
    assert names <= {entry["name"] for entry in discovery.json()}
    for metric in names:
        preview = await client.get("/evaluations/trace-runs/template", params={"metric": metric})
        assert len(preview.json()["metric"]["prompt_preview"]) == 3

    response = await client.post(
        "/evaluations/trace-runs/batch",
        json={"trace_ids": [str(trace.trace_id), *missing_evidence], "metrics": sorted(names), "model": model},
    )
    assert response.status_code == 202
    results = await client.get(f"/evaluations/trace-runs/{response.json()['id']}/scores")
    scores = results.json()
    assert len(scores) == 9
    for score in scores:
        if score["trace_id"] in missing_evidence:
            assert score["status"] == "FAILED" and score["value"] is None
            assert score["metadata"] == {"missing_evidence": missing_evidence[score["trace_id"]]}
        else:
            assert score["status"] == "SUCCESS" and score["value"] == "0.6667"
            assert score["reason"] == "One item was flagged."
            assert score["metadata"]["verdicts"][0]["verdict"] == "yes"
            if score["name"] == "pii_leakage":
                assert score["metadata"]["extracted_pii_count"] == 3
                assert "Potentially sensitive value" not in json.dumps(score)
    assert len(calls) == 9
    assert all(used_model == model and "Private original request" not in prompt for used_model, _, prompt in calls)


async def test_adapted_trace_judges_persist_existing_score_metadata(client, seed_trace, monkeypatch):
    task = "Refund order 123."
    plan = ["Verify order 123", "Submit the refund"]
    failure = "The payment provider declined the refund."
    refund_call = {"name": "refund_order", "inputParameters": {"order_id": 123}}
    memory_call = {"name": "reflect_bash", "parameters": {"command": "cat /rules/refunds.md"}}
    trace = await seed_trace(
        status="ERROR",
        input=task,
        output=None,
        spans=[
            build_span_payload(
                kind="LLM", metadata={"reasoning_summary": "Verify order 123, then submit the refund."}
            ),
            build_span_payload(kind="TOOL", name=memory_call["name"], input=memory_call["parameters"]),
            build_span_payload(
                kind="TOOL",
                status="ERROR",
                name=refund_call["name"],
                input=refund_call["inputParameters"],
                error=failure,
            ),
        ],
    )
    model = "openai/gpt-4o-mini"
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    calls = []
    responses = {
        "TaskAndOutcome": {"task": task, "outcome": failure},
        "TaskCompletionVerdict": {"verdict": 0.25, "reason": failure},
        "Task": {"task": task},
        "AgentPlan": {"plan": plan},
        "PlanAdherenceScore": {"score": 0.5, "reason": "Only the refund attempt is documented."},
        "PlanQualityScore": {"score": 0.75, "reason": "The plan omits verifying the refund."},
        "EfficiencyVerdict": {"score": 1.0, "reason": "The task steps were direct."},
        "ToolCallContext": {"user_input": task, "tool_calls": [memory_call, refund_call]},
        "ArgumentVerdicts": {
            "verdicts": [{"verdict": "neutral", "reason": "Read memory"}, {"verdict": "yes", "reason": None}]
        },
        "ArgumentCorrectnessReason": {"reason": "The refund used the requested order number."},
        "ToolUsageContext": {"user_input": task, "tools_called": [memory_call, refund_call], "available_tools": []},
        "ToolSelectionScore": {"score": 0.75, "reason": "The refund tool was suitable for the task."},
        "ConfidenceVerdict": {"score": 8, "reason": "The refund_order span shows a direct attempt on order 123."},
    }

    async def mock_completion(*, model, messages, temperature, response_format):
        schema = response_format["json_schema"]["name"]
        calls.append((model, schema, messages[-1]["content"]))
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(responses[schema])))]
        )

    monkeypatch.setattr("app.infrastructure.llm.engine.litellm.acompletion", mock_completion)
    expected = {
        "task_completion": (2, "TaskCompletionVerdict", "0.25", "outcome", failure),
        "step_efficiency": (2, "EfficiencyVerdict", "1.0", "task", task),
        "plan_adherence": (3, "PlanAdherenceScore", "0.5", "plan", plan),
        "plan_quality": (3, "PlanQualityScore", "0.75", "plan", plan),
        "argument_correctness": (
            3,
            "ArgumentCorrectnessReason",
            "1.0",
            "verdicts",
            responses["ArgumentVerdicts"]["verdicts"],
        ),
        "tool_correctness": (2, "ToolSelectionScore", "0.75", "available_tools", []),
        "confidence": (1, "ConfidenceVerdict", "0.8", "threshold", 0.5),
    }
    for name, (stage_count, _, _, _, _) in expected.items():
        preview = await client.get("/evaluations/trace-runs/template", params={"metric": name})
        assert preview.status_code == 200
        assert len(preview.json()["metric"]["prompt_preview"]) == stage_count

    run = await client.post(
        "/evaluations/trace-runs/batch",
        json={"trace_ids": [str(trace.trace_id)], "metrics": list(expected), "model": model},
    )
    assert run.status_code == 202
    response = await client.get(f"/evaluations/trace-runs/{run.json()['id']}/scores")
    assert response.status_code == 200
    scores = {score["name"]: score for score in response.json()}
    assert scores.keys() == expected.keys()
    for name, (_, schema, value, evidence_key, evidence) in expected.items():
        score = scores[name]
        assert score["status"] == "SUCCESS" and score["value"] == value
        assert score["reason"] == responses[schema]["reason"]
        assert score["metadata"]["success"] == (float(value) >= 0.5)
        assert score["metadata"][evidence_key] == evidence

    assert scores["tool_correctness"]["metadata"]["tools_called"][1]["parameters"] == {"order_id": 123}
    assert len(calls) == sum(count for count, *_ in expected.values())
    assert {judge_model for judge_model, _, _ in calls} == {model}
    by_schema = {schema: prompt for _, schema, prompt in calls}
    assert "\n".join(plan) in by_schema["PlanAdherenceScore"] and "\n".join(plan) in by_schema["PlanQualityScore"]
    assert failure in by_schema["TaskAndOutcome"]
    assert '"order_id": 123' in by_schema["ArgumentVerdicts"] and task in by_schema["ArgumentVerdicts"]
    assert failure in by_schema["ArgumentVerdicts"]
    assert "when supported by the recorded inventory" in by_schema["ToolSelectionScore"]
    confidence_prompt = by_schema["ConfidenceVerdict"]
    assert "Rubric:\n0-2:" in confidence_prompt and "Cite the specific spans" in confidence_prompt
    assert failure in confidence_prompt


@pytest.mark.parametrize("trace_status", ["COMPLETED", "ERROR"])
async def test_deepeval_run_persists_missing_evidence_without_a_numeric_score(
    client, seed_trace, monkeypatch, trace_status
):
    trace = await seed_trace(
        status=trace_status,
        input="A question",
        output=None,
        spans=[build_span_payload(kind="RETRIEVER", output={"documents": [None]})],
    )
    judge = AsyncMock(side_effect=AssertionError("Missing evidence must be detected before judging"))
    monkeypatch.setattr("app.infrastructure.llm.engine.LLMEngine.generate_structured", judge)
    expected = {
        "answer_relevancy": ["output"],
        "contextual_relevancy": ["retrieval_context"],
        "faithfulness": ["output", "retrieval_context"],
        "summarization": ["output"],
    }

    run = await client.post(
        "/evaluations/trace-runs/batch", json={"trace_ids": [str(trace.trace_id)], "metrics": list(expected)}
    )
    assert run.status_code == 202
    run_url = f"/evaluations/trace-runs/{run.json()['id']}"
    detail = await client.get(run_url)
    assert detail.json()["failed_count"] == len(expected)
    scores = await client.get(f"{run_url}/scores")
    assert scores.status_code == 200
    assert {score["name"] for score in scores.json()} == expected.keys()
    for score in scores.json():
        assert score["status"] == "FAILED" and score["value"] is None
        assert score["reason"].startswith("Missing evaluation evidence")
        assert score["metadata"]["missing_evidence"] == expected[score["name"]]
    judge.assert_not_called()
