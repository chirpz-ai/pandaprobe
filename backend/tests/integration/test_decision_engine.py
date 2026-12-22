"""Run the installed LiteLLM SDK exclusively against synthetic responses on loopback."""

import logging
from functools import partial
from types import SimpleNamespace

import litellm
import pytest
from aiohttp import web
from aiohttp.test_utils import RawTestServer
from litellm.litellm_core_utils.logging_worker import GLOBAL_LOGGING_WORKER
from sqlalchemy import select

from app.infrastructure.db.models import (
    DecisionAttemptModel as Attempt,
    DecisionUsageModel as Usage,
    MinerAssessmentModel as Assessment,
    MinerMeterModel as Meter,
    MinerTargetModel as Target,
)
from app.infrastructure.llm import LLMEngine
from app.infrastructure.llm.decisions import DecisionError
from app.infrastructure.queue.miner import restrict_provider_logging
from app.registry.settings import settings
from tests.benchmarks.canary import custom_panel, panel
from tests.miner_receipts import receipts
from .test_miner_worker import activate, count, drain, synthetic_worker


@pytest.fixture
async def gemini(monkeypatch, caplog):
    """Give the real SDK a loopback destination without changing production configuration."""
    requests, replies = [], []

    async def reply(request):
        requests.append((request.method, request.path, request.headers.get("x-goog-api-key"), await request.json()))
        if not replies:
            return web.Response(status=400)
        response = replies.pop(0)
        if response is None:
            request.transport.abort()
            return web.Response(status=500)
        return response

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("GEMINI_API_KEY", "unrelated")
    monkeypatch.delenv("GEMINI_API_BASE", raising=False)
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "private-synthetic-key")
    monkeypatch.setattr(LLMEngine, "_sync_credentials", lambda self: None)
    caplog.set_level(logging.DEBUG, logger="LiteLLM")
    for name in ("turn_off_message_logging", "redact_messages_in_exceptions", "log_raw_request_response"):
        monkeypatch.setattr(litellm, name, getattr(litellm, name))
    restrict_provider_logging()
    async with RawTestServer(reply) as server:
        local = partial(litellm.asystemone, api_base=str(server.make_url("/")))
        monkeypatch.setattr(litellm, "asystemone", local)
        try:
            yield SimpleNamespace(engine=LLMEngine(), requests=requests, replies=replies)
        finally:
            await GLOBAL_LOGGING_WORKER.stop(discard_pending=True, timeout=5)
            await litellm.close_litellm_async_clients()


async def test_real_litellm_preserves_both_catalogs_and_usage(gemini, caplog, capsys):
    from app.core.evals.decisions.scoring import score_bundle

    frames = custom_panel()[0] + panel()[0]
    raw = receipts(frames)
    raw[frames[0].key]["model_version"] = "reported-revision"
    for frame in frames:
        gemini.replies.append(web.json_response(raw[frame.key]))
        response = await gemini.engine.decide(frame.state, frame.bundle)
        assert response.answers.keys() == frame.bundle.questions.keys()
        assert response.input_tokens == 121
        assert response.cost_nano_usd == 121 * settings.MINER_INPUT_NANO_USD
        assert response.model == frame.bundle.model
        assert response.model_revision == raw[frame.key].get("model_version")
        verdicts = score_bundle(frame.bundle, response.answers, {}, tool_match=frame.tool_match)
        for name, verdict in verdicts.items():
            expected = frame.tool_match if name == "tool_correctness" else 1
            assert verdict.score == expected
    assert len(gemini.requests) == len(frames) == 81
    for frame, (method, route, key, body) in zip(frames, gemini.requests, strict=True):
        assert (method, route, key) == ("POST", "/v1beta/decisions", "private-synthetic-key")
        assert body == frame.body
        assert list(body["questions"]) == list(frame.bundle.questions)
    assert [
        len(req[3]["questions"]) for f, req in zip(frames[:34], gemini.requests[:34], strict=True) if "/" not in f.case
    ] == [35, 35, 9]
    assert list(gemini.requests[0][3]["questions"]["confidence_q0"]["criteria"]) == [str(i) for i in range(11)]
    streams = capsys.readouterr()
    output = streams.out + streams.err + caplog.text
    for private in ("private-synthetic-key", "rail service resumes", "Trains resume Friday"):
        assert private not in output


@pytest.mark.parametrize(
    "status,code,retry",
    [
        (500, "provider_unavailable", True),
        (400, "provider_contract", False),
        (401, "credentials_rejected", False),
        (402, "provider_billing_unavailable", False),
        (403, "credentials_rejected", False),
        (408, "timeout", True),
        (429, "rate_limit", True),
        (503, "provider_unavailable", True),
        (504, "timeout", True),
    ],
)
async def test_litellm_failure_maps_to_one_worker_attempt(gemini, caplog, capsys, status, code, retry):
    bundle = custom_panel()[0][0].bundle
    gemini.replies.append(
        web.json_response(
            {"error": {"code": status, "message": "private-error-marker", "status": "INTERNAL"}},
            status=status,
            headers={"Retry-After": "12"},
        )
    )
    with pytest.raises(DecisionError) as caught:
        await gemini.engine.decide("private-evidence-marker", bundle)
    assert len(gemini.requests) == 1
    error = caught.value
    assert (error.code, error.retryable, error.tokens) == (code, retry, None)
    streams = capsys.readouterr()
    output = streams.out + streams.err + caplog.text + str(error)
    for private in ("private-synthetic-key", "private-evidence-marker", "private-error-marker"):
        assert private not in output


async def test_litellm_disconnect_needs_a_new_worker_permit(gemini):
    gemini.replies.append(None)
    with pytest.raises(DecisionError) as caught:
        await gemini.engine.decide("synthetic", custom_panel()[0][0].bundle)
    assert caught.value.retryable and len(gemini.requests) == 1


async def test_provider_billing_error_stops_dispatch_without_spending_a_customer_event(
    worker, gemini, db_session, seed_trace
):
    service = await activate(db_session, cap=1, session_enabled=False)
    worker.provider = gemini.engine.decide
    gemini.replies.append(
        web.json_response(
            {
                "error": {
                    "code": 402,
                    "message": "Your prepayment credits are depleted.",
                    "status": "RESOURCE_EXHAUSTED",
                }
            },
            status=402,
        )
    )
    await seed_trace(input="First", output="Reply", session_id=None)
    await drain(db_session, worker)
    status = await service.status()
    assert status["state"] == "ERROR" and status["reason"] == "provider_billing_unavailable"
    assert status["pending"] == 0 and status["retry_at"] is None
    assert not await count(db_session, Assessment)
    assert not await count(db_session, Usage, Usage.status.in_(("settled", "reserved")))
    assert await count(db_session, Attempt, Attempt.outcome == status["reason"]) == 1
    meter = await db_session.scalar(select(Meter))
    assert (meter.traces, meter.reserved) == (0, 0)
    await seed_trace(input="Second", output="Reply", session_id=None)
    assert not await drain(db_session, worker)
    assert len(gemini.requests) == 1


@pytest.mark.parametrize(
    "malformed",
    [
        "wrong_model",
        "missing",
        "wrong_label",
        "bad_score",
        "no_confidence",
        "blocked",
        "missing_usage",
        "inconsistent_usage",
        "unreadable",
    ],
)
async def test_rejected_decision_does_not_spend_project_cap(worker, gemini, db_session, seed_trace, malformed):
    db = db_session
    await activate(db, cap=1, mode="custom", metrics=("answer_relevancy",), session_enabled=False)
    worker.provider = gemini.engine.decide
    frame = next(f for f in custom_panel()[0] if f.case.endswith("/answer_relevancy"))
    raw = receipts([frame])[frame.key]
    answers = raw["answers"]
    answers["answer_relevancy_q1"]["noul"] = 0
    good = web.json_response(raw)
    if malformed == "missing":
        del answers["answer_relevancy_q0"]
    elif malformed == "wrong_label":
        answers["answer_relevancy_q2"]["legend"]["3"] = "different level"
    elif malformed == "bad_score":
        answers["answer_relevancy_q2"]["score"] = 0
    elif malformed == "no_confidence":
        del answers["answer_relevancy_q2"]["confidence"]
    elif malformed == "missing_usage":
        del raw["usage"]
    elif malformed == "inconsistent_usage":
        raw["usage"]["total_tokens"] = 99
    elif malformed == "wrong_model":
        raw["model"] = "gemini-decision-1"
    elif malformed == "blocked":
        raw["answers"] = {}
        raw["prompt_feedback"] = {"block_reason": "safety"}
    bad = (
        web.Response(text="{", content_type="application/json")
        if malformed == "unreadable"
        else web.json_response(raw)
    )
    gemini.replies.extend((bad, good))
    await seed_trace(input="First", output="Reply", session_id=None)
    await drain(db, worker)
    assert len(gemini.requests) == 1
    assert not await count(db, Usage, Usage.status.in_(("settled", "reserved")))
    assert not await count(db, Assessment)
    assert await count(db, Target, Target.quality == "unavailable") == 1
    attempt = await db.scalar(select(Attempt))
    assert attempt.outcome == ("safety_blocked" if malformed == "blocked" else "invalid_response")
    if malformed in ("no_confidence", "missing_usage", "inconsistent_usage", "unreadable"):
        assert attempt.input_tokens is None and attempt.cost_nano_usd is None
    else:
        assert attempt.input_tokens == 121 and attempt.cost_nano_usd == 121 * settings.MINER_INPUT_NANO_USD
    await seed_trace(input="Second", output="Reply", session_id=None)
    await drain(db, worker)
    assert len(gemini.requests) == 2 and not gemini.replies
    assert await count(db, Usage, Usage.status == "settled") == 1
    assert await count(db, Target, Target.quality == "passed") == 1
    assert await count(db, Assessment, Assessment.provider_revision.is_(None)) == 1
    meter = await db.scalar(select(Meter))
    assert (meter.traces, meter.reserved) == (1, 0)
