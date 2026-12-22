"""Concurrency and worker failure injection on isolated PostgreSQL and Redis."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import redis.asyncio as redis
from sqlalchemy import select, func, update

from app.core.evals.decisions.schema import Answer, Choice, DecisionResponse, Noul
from app.core.miner.policy import Mutation, Policy
from app.registry.exceptions import ConflictError
from tests.miner_approval import approved, history
from app.infrastructure.db.engine import async_session_factory
from app.infrastructure.db.models import (
    DecisionUsageModel as Usage,
    DecisionAttemptModel as Attempt,
    MinerTargetModel as Target,
    MinerFindingModel as Finding,
    MinerPolicyModel as Miner,
    MinerAssessmentModel as Assessment,
    MinerMeterModel as Meter,
    MinerEvidenceModel as Binding,
    MinerIssueModel as Issue,
)
from app.infrastructure.db.repositories.trace_repo import TraceRepository
from app.infrastructure.llm.decisions import DecisionError
from app.infrastructure.redis.miner import RateLimiter
from app.registry.settings import settings
from app.services.miner_worker_service import MinerWorker
from app.services.miner_service import MinerService
from .conftest import TEST_PROJECT_ID as PROJECT, TEST_ORG_ID as ORG
from .factories import build_span_payload

ACTOR = uuid4()


class Synthetic:
    """Controllable transport, with no access to a real provider."""

    def __init__(self):
        self.calls = []
        self.model_revision = None
        self.low = True
        self.abstain = False
        self.hook = None
        self.error = None

    async def __call__(self, state, bundle):
        """Produce intentionally overlapping flags for the same booking."""
        self.calls.append(state)
        if self.hook:
            await self.hook()
        if self.error:
            raise self.error
        answers = {}
        for key, q in bundle.questions.items():
            if isinstance(q, Noul):
                answers[key] = Answer(probabilities=(0.1 if self.low else 0.9,), confidence=0.9)
            elif isinstance(q, Choice):
                credit = None if self.abstain and None in q.options.values() else float(not self.low)
                winner = next(k for k, v in q.options.items() if v == credit)
                answers[key] = Answer(probabilities=tuple(float(k == winner) for k in q.order), confidence=1)
            else:
                last = len(q.levels) - 1
                level = 0 if self.low else last
                answers[key] = Answer(
                    probabilities=tuple(float(i == level) for i in range(last + 1)),
                    reported_score=level,
                    confidence=0.95,
                )
        return DecisionResponse(
            answers=answers,
            model=bundle.model,
            model_revision=self.model_revision,
            input_tokens=100,
            cost_nano_usd=10000,
            price_revision="test",
        )


@pytest.fixture(name="worker")
async def synthetic_worker(db_session, monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "synthetic")
    monkeypatch.setattr(settings, "MINER_DIGEST_KEY", "s" * 32)
    async with redis.from_url(settings.REDIS_URL, decode_responses=True) as client:
        await client.flushdb()
        yield MinerWorker(async_session_factory, RateLimiter(client), provider=Synthetic())
        await client.flushdb()


async def activate(db, cap=20, **kwargs):
    svc = MinerService(db, PROJECT)
    await svc.mutate(
        "start",
        await approved(svc, Policy(cap=cap, **kwargs)),
        "activate",
        ACTOR,
    )
    await db.commit()
    return svc


async def drain(db, worker, kind=None):
    stmt = update(Target).where(Target.due_at.is_not(None))
    if kind:
        stmt = stmt.where(Target.kind == kind)
    # Advance the session inactivity clock as well as the queue wake-up.
    now = datetime.now(UTC)
    if kind != "trace":
        await db.execute(stmt.where(Target.kind == "session").values(changed_at=now - timedelta(days=1)))
    await db.execute(stmt.values(due_at=now - timedelta(seconds=1)))
    await db.commit()
    claims = await worker.work.claim(20)
    sources = await worker.work.load(claims)
    for claim in claims:
        await worker.process(claim, *worker.prepare(claim, *sources[claim.target_id]))
    db.expire_all()
    return claims


async def count(db, table, *conditions):
    return await db.scalar(select(func.count()).select_from(table).where(*conditions))


async def test_configured_worker_waits_for_explicit_project_activation(worker, db_session, seed_trace):
    """Worker availability alone cannot create a queue, a provider call or a charge."""
    await seed_trace(session_id="historical", input="question", output="reply")
    assert not await drain(db_session, worker)
    assert not worker.provider.calls
    for table in (Miner, Target, Attempt, Usage):
        assert await count(db_session, table) == 0

    await activate(db_session)
    assert not await drain(db_session, worker)
    assert not worker.provider.calls
    await seed_trace(session_id=None, input="next question", output="next reply")
    assert len(await drain(db_session, worker)) == 1
    assert len(worker.provider.calls) == 1
    assert await count(db_session, Usage, Usage.status == "settled") == 1


async def test_flags_replay_correction_and_delete(worker, db_session, seed_trace):
    db = db_session
    await activate(db)
    trace = await seed_trace(
        input="Book a hotel",
        output="Confirmed",
        name="booking",
        spans=[
            build_span_payload(
                kind="TOOL", name="reserve", input={"city": "Paris"}, output={"error": "inventory rejection"}
            )
        ],
    )
    await drain(db, worker)
    assert await count(db, Usage, Usage.status == "settled") == 1
    assert await count(db, Finding, Finding.active) >= 2
    assert await count(db, Target, Target.quality == "flagged") == 1
    repo = TraceRepository(db)
    await repo.upsert_trace(trace)
    await drain(db, worker)
    assert len(worker.provider.calls) == 1
    worker.provider.low = False
    await repo.update_span(trace.spans[0].span_id, trace.trace_id, PROJECT, output={"success": True})
    await drain(db, worker)
    assert await count(db, Finding, Finding.active) == 0
    assert await count(db, Target, Target.quality == "passed") == 1
    assert await count(db, Usage) == 1 and await count(db, Attempt) == 2
    assert not await count(db, Attempt, Attempt.retry)
    await repo.update_trace(trace.trace_id, PROJECT, output="amended")
    await drain(db, worker)
    assert await count(db, Target, Target.quality == "stale") == 1 and len(worker.provider.calls) == 2
    await repo.delete_trace(trace.trace_id, PROJECT)
    await db.commit()
    assert not await count(db, Assessment) and not await count(db, Binding) and not await count(db, Finding)
    assert await count(db, Usage, Usage.status == "settled") == 1


async def test_settled_turn_billing(worker, db_session, seed_trace):
    db = db_session
    await activate(db)
    for i in range(3):
        await seed_trace(session_id="s", input=f"Request {i}", output=f"Answer {i}")
    await drain(db, worker)
    assert await count(db, Usage, Usage.status == "settled") == 4
    t = await db.scalar(select(Target).where(Target.kind == "session"))
    assert len(t.turn_ids) == 3
    await TraceRepository(db).update_trace(t.turn_ids[1], PROJECT, output="corrected")
    await drain(db, worker)
    assert await count(db, Usage, Usage.status == "settled") == 4
    tr = await seed_trace(session_id="s", input="next", output="new")
    await drain(db, worker)
    assert await count(db, Usage, Usage.status == "settled") == 6
    await TraceRepository(db).delete_trace(tr.trace_id, PROJECT)
    assert not await count(db, Target, Target.kind == "session")
    assert await count(db, Usage, Usage.status == "settled") == 6


async def test_pause_while_dispatched_and_cap(worker, db_session, seed_trace):
    db = db_session
    svc = await activate(db, cap=1)
    await seed_trace(input="First", output="Ok")
    await seed_trace(input="Other", output="Ok")

    async def pause():
        res = await svc.mutate("pause", Mutation(expected_version=1), "pause", ACTOR)
        assert res["state"] == "DRAINING"
        await db.commit()

    worker.provider.hook = pause
    await drain(db, worker)
    assert await count(db, Usage, Usage.status == "settled") == 1
    assert len(worker.provider.calls) == 1
    assert (await svc.status())["state"] == "PAUSED"
    res = await svc.mutate("resume", Mutation(expected_version=3), "resume", ACTOR)
    assert res["state"] == "LIMITED"


@pytest.mark.parametrize("operation", ["delete", "edit", "failure"])
async def test_inflight_erasure_supersession_and_retry(worker, db_session, seed_trace, operation):
    db = db_session
    await activate(db)
    tr = await seed_trace(input="Request", output="Ok")

    async def mutate():
        repo = TraceRepository(db)
        if operation == "delete":
            await repo.delete_trace(tr.trace_id, PROJECT)
        if operation == "edit":
            await repo.update_trace(tr.trace_id, PROJECT, output="late")
        await db.commit()

    worker.provider.hook = mutate
    if operation == "failure":
        worker.provider.error = DecisionError("timeout", retryable=True)
    await drain(db, worker)
    assert not await count(db, Usage, Usage.status == "settled")
    assert not await count(db, Assessment)
    assert await count(db, Attempt) == 1
    if operation != "delete":
        worker.provider.error = worker.provider.hook = None
        await drain(db, worker)
        assert await count(db, Usage, Usage.status == "settled") == 1
        assert await count(db, Attempt, Attempt.retry) == int(operation == "failure")


async def test_lease_loss_and_rate_permits(worker, db_session, seed_trace):
    db = db_session
    await activate(db, requests_per_minute=1)
    await seed_trace(input="Request", output="Ok")
    # Claims use PostgreSQL now(). Docker's clock may trail the test host.
    await db.execute(update(Target).values(due_at=func.now()))
    await db.commit()
    (first,) = await worker.work.claim(1)
    assert not await worker.work.claim(1)
    assert not (await worker.limiter.acquire(first, 100)).reason
    assert (await worker.limiter.acquire(first, 100)).reason == "project_rate"
    await db.execute(update(Target).values(expires_at=datetime.now(UTC) - timedelta(minutes=1)))
    await db.commit()
    assert await worker.work.recover() == 1
    (second,) = await worker.work.claim(1)
    assert first.lease != second.lease


async def test_bounded_history_replay_and_cancel(worker, db_session, seed_trace):
    from app.infrastructure.db.repositories.miner_maintenance_repo import (
        dispatch_history,
        repair_rollups,
        reconcile_meters,
    )

    db = db_session
    for i in range(4):
        await seed_trace(input=str(i), output="reply")
    svc = await activate(db)
    end = datetime.now(UTC)
    body = await history(
        svc,
        kind="trace",
        origin="backfill",
        start=end - timedelta(hours=1),
        end=end,
        event_limit=2,
    )
    job = await svc.backfill(body, "b1", ACTOR)
    assert job == await svc.backfill(body, "b1", ACTOR)
    await db.commit()
    assert await dispatch_history(db) == 2
    await db.commit()
    assert await worker.run_once() == 2
    assert await count(db, Usage, Usage.status == "settled") == 2
    await reconcile_meters(db)
    await db.commit()
    await repair_rollups(async_session_factory)
    await svc.backfill(body, "b2", ACTOR)
    await db.commit()
    await dispatch_history(db)
    await db.commit()
    await worker.run_once()
    assert await count(db, Usage, Usage.status == "settled") == 2
    with pytest.raises(ConflictError, match="Preview"):
        await svc.backfill(body.model_copy(update={"event_limit": 4}), "b3", ACTOR)
    updated = await history(svc, kind=body.kind, origin=body.origin, start=body.start, end=body.end, event_limit=4)
    late = await svc.backfill(updated, "b3", ACTOR)
    await db.commit()
    await dispatch_history(db)
    from uuid import UUID

    await svc.cancel(UUID(late["id"]), "cancel", ACTOR)
    await db.commit()
    assert await worker.run_once() == 0


async def test_authorized_worker_crash_releases_and_retries(worker, db_session, seed_trace):
    from app.core.miner.entities import Scan
    from app.core.miner.evidence import project_evidence

    db = db_session
    await activate(db)
    await seed_trace(input="book", output="confirmed")
    await db.execute(update(Target).values(due_at=func.now()))
    await db.commit()
    (claim,) = await worker.work.claim(1)
    _, traces, _ = (await worker.work.load([claim]))[claim.target_id]
    evidence = project_evidence(
        traces, "trace", claim.policy, model=settings.EVAL_DECISION_MODEL, secret=settings.MINER_DIGEST_KEY
    )
    assert await worker.authorize(claim, evidence, Scan("lost", False, False))
    await db.execute(update(Target).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    await db.commit()
    assert await worker.work.recover() == 1
    assert await count(db, Usage, Usage.status == "reserved") == 0
    await drain(db, worker)
    assert await count(db, Usage, Usage.status == "settled") == 1
    assert await count(db, Attempt) == 2
    assert await count(db, Attempt, Attempt.retry) == 1


def _run_probe_replica(port, block):
    """Start the real worker with a synthetic transport in an isolated process."""
    import asyncio
    import os
    from unittest.mock import patch

    from app.infrastructure.llm import LLMEngine
    from app.infrastructure.queue import miner
    from tests.benchmarks.miner import verify_environment

    verify_environment()
    provider = Synthetic()
    if block:
        provider.hook = asyncio.Event().wait
    with (
        patch.dict(os.environ, PORT=str(port)),
        patch.multiple(
            settings,
            GEMINI_API_KEY="synthetic",
            MINER_DIGEST_KEY="s" * 32,
            MINER_WORKER_CONCURRENCY=1,
            MINER_WORKER_STALL_GRACE_SECONDS=2,
            MINER_LEASE_SECONDS=8,
            MINER_TIMEOUT_SECONDS=1,
        ),
        patch.object(LLMEngine, "decide", provider),
    ):
        asyncio.run(miner.run())


async def test_killed_replica_loses_probe_and_replacement_recovers_once(
    worker, db_session, seed_trace, unused_tcp_port
):
    """No cleanup in the killed process, manual lease changes or developer intervention."""
    import asyncio
    import multiprocessing
    import signal
    from contextlib import asynccontextmanager

    import httpx

    db = db_session
    await activate(db, session_enabled=False)
    await seed_trace(input="Book", output="Confirmed", session_id=None)
    await db.execute(update(Target).values(due_at=func.now()))
    await db.commit()

    @asynccontextmanager
    async def replica(block):
        process = multiprocessing.get_context("spawn").Process(
            target=_run_probe_replica, args=(unused_tcp_port, block)
        )
        process.start()
        try:
            async with asyncio.timeout(35):
                while True:
                    assert process.is_alive(), process.exitcode
                    try:
                        if (await client.get("/health")).status_code == 200:
                            break
                    except httpx.ConnectError:
                        pass
                    await asyncio.sleep(0.1)
                yield process
        finally:
            if process.is_alive():
                process.kill()
            await asyncio.to_thread(process.join, 5)
            process.close()

    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{unused_tcp_port}", timeout=2, trust_env=False) as client:
        async with replica(block=True) as first:
            while not await count(db, Attempt, Attempt.outcome == "dispatched"):
                await asyncio.sleep(0.1)
            # The synthetic provider occupies the only slot. The scheduler is
            # still running, and the probe must leave the pending scan alone.
            while (probe := await client.get("/health")).status_code == 200:
                await asyncio.sleep(0.1)
            assert probe.status_code == 503 and probe.text == "all evaluation slots stalled"
            assert await count(db, Usage, Usage.status == "reserved") == 1
            assert await count(db, Attempt, Attempt.outcome == "dispatched") == 1
            first.kill()
            await asyncio.to_thread(first.join, 5)
            assert first.exitcode == -signal.SIGKILL
        with pytest.raises(httpx.ConnectError):
            await client.get("/health")

        async with replica(block=False) as replacement:
            while not await count(db, Usage, Usage.status == "settled"):
                await asyncio.sleep(0.1)
            assert (await client.get("/health")).status_code == 200
            replacement.terminate()
            await asyncio.to_thread(replacement.join, 8)
            assert replacement.exitcode == 0

    assert await count(db, Attempt, Attempt.outcome == "lease_expired") == 1
    assert await count(db, Attempt, Attempt.retry, Attempt.outcome == "published") == 1
    assert await count(db, Usage, Usage.status == "settled") == 1
    assert await count(db, Usage, Usage.status == "reserved") == 0
    assert await count(db, Assessment) == 1
    assert await count(db, Target, Target.lease.is_not(None)) == 0


async def test_redis_outage_and_rate_recovery(worker, db_session, seed_trace, monkeypatch):
    from redis.exceptions import ConnectionError
    from unittest.mock import AsyncMock

    svc = await activate(db_session)
    await seed_trace(input="check", output="response")
    with monkeypatch.context() as patch:
        patch.setattr(worker.limiter.client, "eval", AsyncMock(side_effect=ConnectionError("offline")))
        await drain(db_session, worker)
        assert not worker.provider.calls and not await count(db_session, Usage)
        delayed = await svc.status()
        assert delayed["state"] == "LIMITED" and delayed["reason"] == "rate_control_unavailable"
        assert delayed["deferred"] == 1 and delayed["retry_at"] and delayed["oldest_deferred_at"]
        assert (await db_session.get(Miner, PROJECT)).state == "RUNNING"
    await drain(db_session, worker)
    assert len(worker.provider.calls) == 1
    assert (await svc.status())["state"] == "RUNNING"


async def test_no_provider_for_empty_oversized_or_ambiguous(worker, db_session, seed_trace):
    await activate(db_session)
    await seed_trace()
    await seed_trace(input="x" * 100000, output="test")
    await seed_trace(session_id="s", user_id="a")
    await seed_trace(session_id="s", user_id="b")
    await drain(db_session, worker)
    assert not worker.provider.calls
    assert not await count(db_session, Usage)
    assert await count(db_session, Target, Target.quality == "unavailable") == 5


async def test_history_fresh_only_on_success_and_replay(worker, db_session, seed_trace):
    from uuid import UUID
    from app.infrastructure.db.repositories.miner_maintenance_repo import dispatch_history

    db = db_session
    svc = await activate(db)
    trace = await seed_trace(input="find rovers", output="results")
    await drain(db, worker)
    before = await db.scalar(select(Target))
    original = (before.current_id, before.scan_id, before.generation)
    end = datetime.now(UTC)
    request = await history(
        svc,
        kind="trace",
        origin="backfill",
        start=end - timedelta(hours=1),
        end=end,
        event_limit=5,
        fresh=True,
    )
    job = await svc.backfill(request, "fresh-1", ACTOR)
    await db.commit()
    assert await dispatch_history(db) == 1
    await svc.cancel(UUID(job["id"]), "cancel-1", ACTOR)
    await db.commit()
    await db.refresh(before)
    assert (before.current_id, before.scan_id, before.generation) == original
    assert before.quality == "flagged" and before.intent == "initial"
    await TraceRepository(db).upsert_trace(trace)
    await drain(db, worker)
    assert len(worker.provider.calls) == 1
    next_job = await svc.backfill(request, "fresh-2", ACTOR)
    await db.commit()
    assert await dispatch_history(db) == 1
    await db.commit()
    assert await worker.run_once() == 1
    assert await count(db, Usage, Usage.status == "settled") == 2
    await db.refresh(before)
    assert before.intent == next_job["id"] and before.scan_id != original[1]
    await TraceRepository(db).upsert_trace(trace)
    await drain(db, worker)
    assert len(worker.provider.calls) == 2


async def test_reclassification_without_egress_or_billing(worker, db_session, seed_trace):
    from app.infrastructure.db.repositories.miner_grouping_repo import reclassify

    db = db_session
    svc = await activate(db, mode="custom", metrics=("answer_relevancy",), session_enabled=False)
    await seed_trace(input="hello", output="hi")
    await drain(db, worker)
    assert await count(db, Target, Target.quality == "flagged") == 1
    policy = Policy(
        cap=20, mode="custom", metrics=("answer_relevancy",), session_enabled=False, thresholds={"answer_relevancy": 0}
    )
    changed = await svc.mutate("configure", await approved(svc, policy, 1), "lower", ACTOR)
    assert changed["recomputing"]
    await db.commit()
    assert await reclassify(db) == 1
    await db.commit()
    assert await count(db, Target, Target.quality == "passed") == 1
    assert await count(db, Finding, Finding.active) == 0
    assert await count(db, Usage, Usage.status == "settled") == 1 and len(worker.provider.calls) == 1
    assert not (await svc.status())["recomputing"] and await reclassify(db) == 0


async def test_only_settled_in_scope_sessions_and_erasure_fence(worker, db_session, seed_trace):
    db = db_session
    await seed_trace(input="past", output="old", session_id="pre-existing")
    svc = await activate(
        db,
        mode="custom",
        metrics=("conversation_completeness",),
        trace_enabled=False,
        excluded_tools=("do_not_share",),
    )
    await seed_trace(input="new", output="ok", session_id="pre-existing")
    await seed_trace(
        input="private",
        output="ok",
        session_id="private",
        spans=[build_span_payload(name="do_not_share", kind="TOOL")],
    )
    await drain(db, worker)
    assert not worker.provider.calls
    await svc.mutate("pause", Mutation(expected_version=1), "pause", ACTOR)
    await seed_trace(input="paused", output="later", session_id="gap")
    await svc.mutate("resume", Mutation(expected_version=2), "resume", ACTOR)
    await db.commit()
    await seed_trace(input="now", output="next", session_id="gap")
    trace = await seed_trace(input="find hotel", output="ok", session_id="before-move")
    await drain(db, worker)
    assert len(worker.provider.calls) == 1
    repo = TraceRepository(db)
    trace.session_id = "after-move"
    await repo.upsert_trace(trace)
    await db.commit()
    assert await count(db, Target, Target.current_id.is_not(None)) == 0
    assert await count(db, Target, Target.due_at.is_not(None)) == 2
    await repo.delete_trace(trace.trace_id, PROJECT)
    await db.commit()
    assert not await count(db, Target, Target.session_id.in_(["before-move", "after-move"]))
    await repo.upsert_trace(trace)
    await db.commit()
    assert not await drain(db, worker)
    assert len(worker.provider.calls) == 1


async def test_delete_finishes_pending_drain_without_charge(worker, db_session, seed_trace):
    db = db_session
    svc = await activate(db)
    trace = await seed_trace(input="Book", output="Ok")

    async def erase():
        pending = await svc.mutate("pause", Mutation(expected_version=1), "pause", ACTOR)
        assert pending["state"] == "DRAINING" and pending["pending"] == 1
        await TraceRepository(db).delete_trace(trace.trace_id, PROJECT)
        await db.commit()
        assert (await svc.status())["state"] == "PAUSED"
        assert not await count(db, Usage, Usage.status == "reserved")

    worker.provider.hook = erase
    await drain(db, worker)
    assert not await count(db, Target)
    assert not await count(db, Usage, Usage.status == "settled")
    assert await count(db, Attempt, Attempt.outcome == "superseded") == 1
    assert (await svc.status())["version"] == 3


async def test_delete_replaces_and_then_forgets_issue_example(worker, db_session, seed_trace):
    db = db_session
    await activate(db)
    first = await seed_trace(name="check-in", input="Book", output="Done")
    last = await seed_trace(name="check-in", input="Book", output="Done")
    await drain(db, worker)
    repo = TraceRepository(db)
    assert await count(db, Issue, Issue.label != "Archived issue") > 0
    await repo.delete_trace(first.trace_id, PROJECT)
    await db.commit()
    assert await count(db, Issue, Issue.label != "Archived issue") > 0
    await repo.delete_trace(last.trace_id, PROJECT)
    await db.commit()
    assert all(not i.features and i.label == "Archived issue" for i in await db.scalars(select(Issue)))
    assert not await count(db, Finding)
    assert await count(db, Usage, Usage.status == "settled") == 2


async def test_no_implicit_backlog_after_provider_configuration_repair(worker, db_session, seed_trace):
    db = db_session
    svc = await activate(db)
    for _ in range(3):
        await seed_trace(input="Test", output="Response")
    worker.provider.error = DecisionError("credentials_rejected")
    await db.execute(update(Target).values(due_at=func.now()))
    await db.commit()
    assert await worker.run_once(1) == 1
    status = await svc.status()
    assert status["state"] == "ERROR" and status["gap_start"]
    worker.provider.error = None
    await svc.mutate("resume", Mutation(expected_version=status["version"]), "repair", ACTOR)
    await db.commit()
    assert not await drain(db, worker)
    assert len(worker.provider.calls) == 1
    await seed_trace(input="New", output="Response")
    await drain(db, worker)
    assert await count(db, Usage, Usage.status == "settled") == 1


async def test_crashes_before_authorization_exhaust_retry_budget(worker, db_session, seed_trace, monkeypatch):
    db = db_session
    await activate(db)
    await seed_trace(input="Test", output="Response")
    monkeypatch.setattr(settings, "MINER_MAX_ATTEMPTS", 2)
    await db.execute(update(Target).values(due_at=func.now()))
    await db.commit()
    for _ in range(2):
        assert len(await worker.work.claim(1)) == 1
        await db.execute(update(Target).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        await db.commit()
        assert await worker.work.recover() == 1
    assert not await worker.work.claim(1)
    assert await count(db, Target, Target.quality == "unavailable", Target.attempts == 2) == 1
    assert not await count(db, Usage)


@pytest.mark.parametrize("trusted", [True, False])
async def test_close_signal_cannot_settle_a_newer_turn(worker, db_session, seed_trace, trusted):
    await activate(db_session, trust_session_close=trusted, session_quiet_seconds=7200)
    now = datetime.now(UTC)

    async def pending():
        db_session.expire_all()
        target = await db_session.scalar(select(Target).where(Target.kind == "session"))
        return (target.due_at - target.changed_at).total_seconds()

    await seed_trace(
        session_id="t", input="Already", output="OK", started_at=now, metadata={"miner.session_closed": True}
    )
    assert await pending() == (1 if trusted else 7200)
    await seed_trace(session_id="t", input="Latest", output="Next", started_at=now + timedelta(minutes=1))
    await seed_trace(
        session_id="t",
        input="Old",
        output="OK",
        started_at=now - timedelta(minutes=1),
        metadata={"miner.session_closed": True},
    )
    assert await pending() == 7200
    await seed_trace(
        session_id="t",
        input="Next",
        output="OK",
        started_at=now + timedelta(minutes=2),
        metadata={"miner.session_closed": "true"},
    )
    assert await pending() == 7200
    await drain(db_session, worker, kind="session")
    target = await db_session.scalar(select(Target).where(Target.kind == "session"))
    assert target.local_evidence["closure"] == "inferred" and len(target.turn_ids) == 4
    await seed_trace(
        session_id="t",
        input="Final",
        output="OK",
        started_at=now + timedelta(minutes=3),
        metadata={"miner.session_closed": True},
    )
    assert await pending() == (1 if trusted else 7200)
    await drain(db_session, worker, kind="session")
    assert (await db_session.scalar(select(Target).where(Target.kind == "session"))).local_evidence["closure"] == (
        "explicit" if trusted else "inferred"
    )
    assert await count(db_session, Usage, Usage.status == "settled") == 2


async def test_private_sibling_closes_session_to_provider(worker, db_session, seed_trace):
    await activate(db_session)
    await seed_trace(input="Never ship", output="hidden", metadata={"miner.exclude": "true"}, session_id="t")
    await seed_trace(input="public", output="visible", session_id="t")
    await drain(db_session, worker)
    assert len(worker.provider.calls) == 1 and "Never ship" not in worker.provider.calls[0]
    assert await count(db_session, Target, Target.kind == "session", Target.quality == "unavailable") == 1
    assert await count(db_session, Usage) == 1


async def test_stalled_execution_recovers_and_reports_provisional_scan(worker, db_session, seed_trace):
    from app.registry.constants import TraceStatus

    db = db_session
    await activate(db)
    trace = await seed_trace(input="x", output="y", status="RUNNING")
    target = await db.scalar(select(Target))
    assert target.due_at == target.changed_at + timedelta(hours=6)
    assert target.quality == "waiting" and not await worker.work.claim(1)
    await drain(db, worker)
    assert await count(db, Target, Target.reason == "stalled task", Target.quality == "unavailable") == 1
    assert not worker.provider.calls and not await count(db, Usage)
    await TraceRepository(db).update_trace(trace.trace_id, PROJECT, status=TraceStatus.COMPLETED)
    await db.execute(update(Target).values(first_dirty=datetime.now(UTC) - timedelta(minutes=7)))
    await TraceRepository(db).update_trace(trace.trace_id, PROJECT, output="final")
    await db.commit()
    db.expire_all()
    target = await db.scalar(select(Target))
    assert target.due_at <= datetime.now(UTC)
    await drain(db, worker)
    target = await db.scalar(select(Target))
    assert target.local_evidence["provisional"] and target.current_id and await count(db, Usage) == 1


async def test_erased_redelivery_cannot_enter_history_or_other_turns(worker, db_session, seed_trace):
    """An SDK redelivery during deletion drain cannot bypass the tombstone through a sibling turn."""
    from app.core.miner.entities import Estimate
    from app.infrastructure.db.repositories.miner_maintenance_repo import dispatch_history
    from app.infrastructure.db.repositories.miner_forecast_repo import sample

    svc = await activate(db_session)
    repo = TraceRepository(db_session)
    removed = await seed_trace(input="never-forward-this", output="secret", session_id="again")
    await repo.delete_trace(removed.trace_id, PROJECT)
    await db_session.commit()
    await repo.upsert_trace(removed)
    await db_session.commit()
    end = datetime.now(UTC)
    window = dict(kind="trace", origin="backfill", start=end - timedelta(days=1), end=end, event_limit=100, fresh=True)
    forecast = await sample(db_session, None, PROJECT, Estimate(policy=Policy(cap=20), **window), window["start"], end)
    assert not sum(day.tasks for day in forecast.days)
    await svc.backfill(await history(svc, **window), "retry", ACTOR)
    assert await dispatch_history(db_session) == 0
    await db_session.commit()
    await seed_trace(input="other", output="ok", session_id="again")
    await drain(db_session, worker)
    assert len(worker.provider.calls) == 1
    assert "never-forward-this" not in worker.provider.calls[0]
    assert await count(db_session, Target, Target.trace_id == removed.trace_id) == 0
    assert await count(db_session, Target, Target.kind == "session", Target.quality == "unavailable") == 1
    assert await count(db_session, Usage, Usage.status == "settled") == 1


async def test_each_activated_project_can_backfill_and_publish_independently(worker, db_session, seed_trace):
    from app.infrastructure.db.models import ProjectModel
    from app.infrastructure.db.repositories.miner_maintenance_repo import dispatch_history

    db = db_session
    source = await seed_trace(input="active", output="scope")
    other = uuid4()
    db.add(ProjectModel(id=other, name="another", org_id=ORG))
    await db.commit()
    await TraceRepository(db).upsert_trace(
        source.model_copy(update={"project_id": other, "trace_id": uuid4(), "spans": []})
    )
    first = await activate(db)
    second = MinerService(db, other)
    await second.mutate(
        "start",
        await approved(second, Policy(cap=20)),
        "activate",
        ACTOR,
    )
    end = datetime.now(UTC)
    window = dict(
        kind="trace",
        origin="backfill",
        start=end - timedelta(days=1),
        end=end,
        event_limit=1,
    )
    body = await history(first, **window)
    await first.backfill(body, "first", ACTOR)
    with pytest.raises(ConflictError, match="Preview"):
        await second.backfill(body, "second", ACTOR)
    await second.backfill(await history(second, **window), "second", ACTOR)
    await db.commit()
    assert await dispatch_history(db, limit=0) == 0
    for _ in range(2):
        assert await dispatch_history(db) == 1
        await db.commit()
    assert {claim.project_id for claim in await drain(db, worker)} == {PROJECT, other}
    for project in (PROJECT, other):
        assert await count(db, Target, Target.project_id == project, Target.current_id.is_not(None)) == 1
        assert await count(db, Usage, Usage.project_id == project, Usage.status == "settled") == 1


async def test_paused_edit_invalidates_published_trace_and_session(worker, db_session, seed_trace):
    db = db_session
    control = await activate(db)
    trace = await seed_trace(session_id="gap", input="book", output="confirmed")
    await drain(db, worker)
    assert await count(db, Target, Target.current_id.is_not(None)) == 2
    await control.mutate("pause", Mutation(expected_version=1), "pause", ACTOR)
    await db.commit()
    await TraceRepository(db).update_trace(trace.trace_id, PROJECT, output="cancelled")
    await db.commit()
    assert await count(db, Target, Target.current_id.is_(None), Target.due_at.is_(None)) == 2
    assert (await control.status())["state"] == "PAUSED"
    await control.mutate("resume", Mutation(expected_version=2), "resume", ACTOR)
    await db.commit()
    assert not await drain(db, worker)
    assert await count(db, Target, Target.current_id.is_(None)) == 2
    assert await count(db, Usage, Usage.status == "settled") == 2


async def test_cached_session_membership_restores_its_own_correction_budget(worker, db_session, seed_trace):
    db = db_session
    await activate(db, mode="custom", metrics=("conversation_completeness",), trace_enabled=False)
    repo = TraceRepository(db)

    async def target():
        return await db.scalar(select(Target).where(Target.conversation_id == "booking"))

    first = await seed_trace(
        session_id="booking",
        input="reserve seat",
        output="reserved",
        name="reserve",
        release="original",
        started_at=datetime.now(UTC) - timedelta(hours=3),
    )
    await drain(db, worker)
    initial_id, initial_time = (await target()).scan_id, (await target()).last_scan
    await repo.update_trace(first.trace_id, PROJECT, output="changed")
    await drain(db, worker)
    assert (await target()).corrections == 1
    second = await seed_trace(
        session_id="booking", input="next", output="ok", name="change", release="next", started_at=datetime.now(UTC)
    )
    await drain(db, worker)
    later_id = (await target()).scan_id
    assert (await target()).workflow == "change" and (await target()).release == "next"
    assert later_id != initial_id and (await target()).reopens == 1
    await repo.update_trace(second.trace_id, PROJECT, session_id=None)
    await drain(db, worker)
    restored = await target()
    assert restored.scan_id == initial_id and restored.last_scan == initial_time
    assert restored.source_at == first.started_at and restored.workflow == "reserve"
    assert restored.release == "original"
    assert restored.corrections == 1 and restored.reopens == 1
    await repo.update_trace(first.trace_id, PROJECT, output="further change")
    await drain(db, worker)
    assert (await target()).quality == "stale" and len(worker.provider.calls) == 3
    await repo.update_trace(second.trace_id, PROJECT, session_id="booking")
    await drain(db, worker)
    restored = await target()
    assert restored.scan_id == later_id and restored.reopens == restored.corrections == 1
    assert await count(db, Usage, Usage.status == "settled") == 2
    assert await count(db, Attempt, Attempt.outcome == "corrected") == 2


async def test_history_close_checks_the_newest_task_not_the_last_to_arrive(worker, db_session, seed_trace):
    from app.core.miner.entities import Estimate
    from app.infrastructure.db.repositories.miner_maintenance_repo import dispatch_history
    from app.services.miner_usage_service import MinerUsage

    db = db_session
    now = datetime.now(UTC)
    for session, last in [("unsettled", False), ("settled", True)]:
        await seed_trace(
            session_id=session,
            input="late",
            output="ok",
            started_at=now,
            name="completed",
            release="final",
            metadata={"miner.session_closed": last},
        )
        await seed_trace(
            session_id=session,
            input="older",
            output="ok",
            started_at=now - timedelta(hours=1),
            metadata={"miner.session_closed": not last},
        )
    cfg = dict(trust_session_close=True, session_quiet_seconds=7200)
    svc = await activate(db, **cfg)
    bounds = dict(kind="session", origin="backfill", start=now - timedelta(minutes=20), end=datetime.now(UTC))
    async with redis.from_url(settings.REDIS_URL, decode_responses=True) as r:
        result = await MinerUsage(db, r, PROJECT).estimate(Estimate(policy=Policy(cap=20, **cfg), **bounds))
        assert result["sample_eligible_sessions"] == 1
    await svc.backfill(await history(svc, event_limit=10, **bounds), "close", ACTOR)
    await db.commit()
    assert await dispatch_history(db) == 1
    await db.commit()
    assert await worker.run_once() == 1
    target = (await db.scalars(select(Target).where(Target.kind == "session"))).one()
    assert target.conversation_id == "settled" and target.local_evidence["closure"] == "explicit"
    assert (target.source_at, target.workflow, target.release) == (now, "completed", "final")
    from app.infrastructure.db.models import MinerRollupModel as Rollup

    hours = set(await db.scalars(select(Rollup.bucket).where(Rollup.kind == "session", Rollup.dirty.is_(True))))
    at = now.replace(minute=0, second=0, microsecond=0)
    assert hours == {at, at - timedelta(hours=1)}
    assert await count(db, Usage, Usage.status == "settled") == 1


async def test_concurrent_old_close_cannot_bypass_the_session_quiet_period(worker, db_session):
    """An older writer's statement snapshot can predate the newer turn's commit."""
    import asyncio
    from sqlalchemy import text

    from app.core.traces.entities import Trace

    db = db_session
    await activate(
        db,
        mode="custom",
        trace_enabled=False,
        metrics=("conversation_completeness",),
        trust_session_close=True,
        session_quiet_seconds=7200,
    )
    now = datetime.now(UTC)

    def turn(*, older: bool):
        return Trace(
            trace_id=uuid4(),
            project_id=PROJECT,
            name="Booking",
            session_id="concurrent",
            status="COMPLETED",
            started_at=now - timedelta(seconds=int(older)),
            input="older" if older else "newer",
            output="ok",
            metadata={"miner.session_closed": older},
        )

    await TraceRepository(db).upsert_trace(turn(older=False))
    async with async_session_factory() as other:
        pid = await other.scalar(text("SELECT pg_backend_pid()"))
        arrival = asyncio.create_task(TraceRepository(other).upsert_trace(turn(older=True)))
        try:
            async with asyncio.timeout(5):
                while not await db.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid}):
                    await asyncio.sleep(0.01)
        finally:
            await db.commit()
            await arrival
        await other.commit()
    queued = await db.scalar(select(Target).where(Target.kind == "session"))
    assert queued.due_at >= queued.changed_at + timedelta(seconds=7200)
    # Even a premature wake-up caused by a stale snapshot must not authorize.
    await db.execute(update(Target).values(due_at=func.now()))
    await db.commit()
    assert await worker.run_once() == 1
    db.expire_all()
    target = await db.scalar(select(Target).where(Target.kind == "session"))
    assert not worker.provider.calls and not await count(db, Usage) and not await count(db, Attempt)
    assert target.due_at >= target.changed_at + timedelta(seconds=7200)
    assert not target.lease and target.current_id is None and target.quality == "waiting"
    await drain(db, worker, kind="session")
    assert await count(db, Usage, Usage.status == "settled") == 1
    target = await db.scalar(select(Target).where(Target.kind == "session"))
    assert target.local_evidence["closure"] == "inferred" and len(target.turn_ids) == 2


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("budget", [1, 2])
async def test_late_provider_completion_before_reaper_neither_strands_nor_charges(
    worker, db_session, seed_trace, monkeypatch, fail, budget
):
    db = db_session
    monkeypatch.setattr(settings, "MINER_MAX_ATTEMPTS", budget)
    await activate(db)
    await seed_trace(input="book", output="confirmed")

    async def expire():
        past = datetime.now(UTC) - timedelta(seconds=1)
        await db.execute(update(Target).values(expires_at=past))
        await db.execute(update(Usage).values(expires_at=past))
        await db.commit()

    worker.provider.hook = expire
    if fail:
        worker.provider.error = DecisionError("timeout", retryable=True)
    await drain(db, worker)
    target = (await db.scalars(select(Target))).one()
    assert target.lease is target.current_id is None and target.attempts == 1
    assert (target.due_at is not None) == (budget > 1)
    assert target.quality == ("waiting" if budget > 1 else "unavailable")
    assert not await count(db, Assessment) and not await count(db, Usage, Usage.status != "released")
    assert await count(db, Attempt, Attempt.outcome == "lease_expired") == 1
    assert await worker.work.recover() == 0

    worker.provider.hook = worker.provider.error = None
    await drain(db, worker)
    assert len(worker.provider.calls) == budget
    assert await count(db, Usage, Usage.status == "settled") == budget - 1
    assert await count(db, Attempt, Attempt.retry) == budget - 1


async def test_dispatch_fence_catches_earlier_claim_and_preserves_work_after_cache_loss(
    worker, db_session, seed_trace
):
    """Hold the operator's transaction open until a real authorizer is waiting for it."""
    import asyncio
    from sqlalchemy import text
    from app.infrastructure.db.repositories.miner_dispatch_repo import control_dispatch, current_control

    db = db_session
    await activate(db, session_enabled=False)
    await seed_trace(input="first", output="ok", session_id=None)
    await db.execute(update(Target).values(due_at=datetime.now(UTC) - timedelta(seconds=1)))
    await db.commit()
    (claim,) = await worker.work.claim(1)
    sources = await worker.work.load([claim])
    prepared = worker.prepare(claim, *sources[claim.target_id])
    assert not (await current_control(db)).suspended
    stop = await control_dispatch(db, suspend=True)
    assert stop.suspended
    work = asyncio.create_task(worker.process(claim, *prepared))
    try:
        async with asyncio.timeout(5):
            wait = text("""SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory'
                       AND NOT granted AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))""")
            while not await db.scalar(wait):
                await asyncio.sleep(0.01)
    finally:
        await db.commit()
        await work
    target = await db.get(Target, claim.target_id, populate_existing=True)
    assert target.reason == "egress_disabled" and target.lease is None and target.attempts == 0
    assert target.due_at is not None and target.quality == "waiting"
    assert not await count(db, Usage) and not await count(db, Attempt) and not worker.provider.calls
    assert (await worker.limiter.capacity())["requests_last_minute"] == 0
    await worker.limiter.client.flushdb()
    await seed_trace(input="second", output="ok", session_id=None)
    assert not await drain(db, worker)
    assert await count(db, Target, Target.due_at.is_not(None)) == 2
    assert (await db.get(Miner, PROJECT)).state == "RUNNING"
    with pytest.raises(ConflictError):
        await control_dispatch(db, suspend=False, expected_revision=stop.revision - 1)
    await db.rollback()
    assert await control_dispatch(db, suspend=True) == stop
    resumed = await control_dispatch(db, suspend=False, expected_revision=stop.revision)
    await db.commit()
    assert not resumed.suspended and resumed.revision > stop.revision
    await drain(db, worker)
    assert len(worker.provider.calls) == 2 and await count(db, Usage, Usage.status == "settled") == 2


async def test_fleet_stop_allows_an_authorized_request_to_finish_only(worker, db_session, seed_trace):
    import asyncio
    from app.infrastructure.db.repositories.miner_dispatch_repo import control_dispatch

    db = db_session
    await activate(db, session_enabled=False)
    for i in range(2):
        await seed_trace(input=f"input {i}", output="ok", session_id=None)

    async def suspend():
        # A worker must never carry the transaction lock over the provider call.
        async with asyncio.timeout(5), async_session_factory.begin() as admin:
            await control_dispatch(admin, suspend=True)

    worker.provider.hook = suspend
    await drain(db, worker)
    assert len(worker.provider.calls) == 1
    assert await count(db, Attempt) == 1 and await count(db, Usage, Usage.status == "settled") == 1
    assert await count(db, Target, Target.due_at.is_not(None), Target.lease.is_(None)) == 1
    assert not await drain(db, worker)


async def test_stopping_process_releases_unstarted_work_to_another_worker(worker, db_session, seed_trace):
    db = db_session
    await activate(db, session_enabled=False)
    await seed_trace(input="one", output="ok", session_id=None)
    worker.stopping = True
    await drain(db, worker)
    assert not worker.provider.calls and not await count(db, Attempt)
    assert (await db.scalar(select(Target))).attempts == 0
    replacement = MinerWorker(async_session_factory, worker.limiter, provider=Synthetic())
    assert await replacement.run_once() == 1
    assert await count(db, Usage, Usage.status == "settled") == 1


@pytest.mark.parametrize("when", ["dispatch", "publication", "resume"])
async def test_superseded_consent_fences_new_and_inflight_charges(when, worker, db_session, seed_trace):
    svc = await activate(db_session)
    await seed_trace(input="Book", output="Confirmed")

    async def supersede():
        async with async_session_factory.begin() as writer:
            record = await writer.get(Miner, PROJECT)
            record.consent = {**record.consent, "policy_version": "outdated"}

    if when == "resume":
        await svc.mutate("pause", Mutation(expected_version=1), "hold", ACTOR)
        await db_session.commit()
        await supersede()
        with pytest.raises(ConflictError, match="data sharing"):
            await svc.mutate("resume", Mutation(expected_version=2), "resume-new", ACTOR)
    else:
        await db_session.commit()
        if when == "publication":
            worker.provider.hook = supersede
        else:
            await supersede()
        await drain(db_session, worker)
        assert len(worker.provider.calls) == int(when == "publication")
        target = (await db_session.scalars(select(Target))).one()
        assert target.due_at is None and target.quality == "unavailable" and target.reason == "consent_required"
        status = await svc.status()
        assert status["state"] == "ERROR" and status["requires_approval"]
        command = await approved(svc, Policy(cap=20), version=status["version"])
        next_status = await svc.mutate("configure", command, "renewed", ACTOR)
        assert next_status["state"] == "PAUSED" and not next_status["requires_approval"]
    assert await count(db_session, Usage, Usage.status.in_(["reserved", "settled"])) == 0
    assert await count(db_session, Assessment) == 0


async def test_revocation_releases_inflight_receipt_without_reversing_paid_work(worker, db_session, seed_trace):
    """Revocation must cover a lost process even before its lease expires."""
    from app.infrastructure.db.repositories.billing_repo import BillingRepository
    from app.registry.constants import SubscriptionPlan

    await activate(db_session)
    await seed_trace(input="Find hotel", output="Here")
    await drain(db_session, worker)
    await seed_trace(input="Book hotel", output="Confirmed")

    async def revoke():
        assert await count(db_session, Usage, Usage.status == "reserved") == 1
        await BillingRepository(db_session).update_subscription(ORG, plan=SubscriptionPlan.HOBBY)
        await db_session.commit()
        # No callback, reaper or late receipt has run yet.
        assert await count(db_session, Usage, Usage.status == "reserved") == 0
        meter = await db_session.scalar(select(Meter).execution_options(populate_existing=True))
        assert (meter.traces, meter.sessions, meter.reserved) == (1, 0, 0)

    worker.provider.hook = revoke
    await drain(db_session, worker)
    assert await count(db_session, Usage, Usage.status == "released") == 1
    assert await count(db_session, Usage, Usage.status == "settled") == 1
    assert await count(db_session, Assessment) == 1
    assert await count(db_session, Attempt, Attempt.outcome == "superseded") == 1
    assert not await worker.work.claim(1)


@pytest.mark.parametrize(
    "scope",
    [
        {},
        {"session_enabled": False},
        {"trace_enabled": False, "mode": "custom", "metrics": ("conversation_completeness",)},
    ],
)
async def test_overlapping_redelivery_cannot_restore_deleted_target(worker, db_session, seed_trace, scope):
    """The replay starts before the tombstone commits and resumes after the original row disappears."""
    import asyncio
    from sqlalchemy import text
    from app.infrastructure.db.models import MinerErasureModel as Erasure, TraceModel

    await activate(db_session, **scope)
    removed = await seed_trace(input="removed", output="do not send", session_id="overlap")
    started = asyncio.Future()

    async def replay():
        async with async_session_factory.begin() as db:
            started.set_result(await db.scalar(text("select pg_backend_pid()")))
            await TraceRepository(db).upsert_trace(removed)

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        assert await TraceRepository(db_session).delete_trace(removed.trace_id, PROJECT)
        tasks.create_task(replay())
        pid = await started
        while not await db_session.scalar(text("select pg_backend_pid()=any(pg_blocking_pids(:pid))"), {"pid": pid}):
            await asyncio.sleep(0.01)
        await db_session.commit()

    # Ingestion retains its established redelivery contract. The newly
    # committed tombstone excludes the trace from all Miner scheduling.
    assert await db_session.get(TraceModel, removed.trace_id)
    assert await count(db_session, Erasure, Erasure.project_id == PROJECT) == 1
    assert await count(db_session, Target) == 0
    assert await drain(db_session, worker) == []
    assert not worker.provider.calls and not await count(db_session, Usage)


@pytest.mark.parametrize("boundary", ["before_dispatch", "during_request", "already_renewed"])
async def test_period_rollover_defers_without_operator_restart_or_stale_publication(
    worker, db_session, seed_trace, boundary
):
    from app.infrastructure.db.models import SubscriptionModel, UsageRecordModel
    from app.infrastructure.db.repositories.billing_repo import BillingRepository
    from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger

    db = db_session
    svc = await activate(db, cap=2)
    await seed_trace(input="Reserve", output="Confirmed")
    original = await db.scalar(select(SubscriptionModel.current_period_start).where(SubscriptionModel.org_id == ORG))
    start = None

    async def renew():
        end = start + timedelta(days=30)
        await BillingRepository(db).update_subscription(ORG, current_period_start=start, current_period_end=end)
        await BillingRepository(db).create_usage_record(ORG, start, end)
        await db.commit()

    async def cutover():
        nonlocal start
        start = datetime.now(UTC)
        assert start > original
        await db.execute(
            update(SubscriptionModel).where(SubscriptionModel.org_id == ORG).values(current_period_end=start)
        )
        await db.execute(update(UsageRecordModel).where(UsageRecordModel.org_id == ORG).values(period_end=start))
        await db.execute(update(Usage).where(Usage.status == "reserved").values(expires_at=start, period_end=start))
        if boundary == "already_renewed":
            await DecisionLedger(db).check_close(ORG, original)
            await db.execute(update(UsageRecordModel).where(UsageRecordModel.org_id == ORG).values(billed=True))
            await renew()
        else:
            await db.commit()

    if boundary == "before_dispatch":
        await cutover()
    else:
        worker.provider.hook = cutover
    await drain(db, worker)
    worker.provider.hook = None
    assert len(worker.provider.calls) == int(boundary != "before_dispatch")
    assert not await count(db, Assessment)
    assert not await count(db, Usage, Usage.status.in_(["settled", "reserved"]))
    assert (await db.get(Miner, PROJECT)).state == "RUNNING"
    target = (await db.scalars(select(Target))).one()
    assert target.due_at and target.lease is None and target.quality == "waiting"
    status = await svc.status()
    assert status["state"] == "LIMITED" and status["reason"] == "awaiting billing period" and status["deferred"] == 1
    if boundary != "before_dispatch":
        first = (await db.scalars(select(Attempt))).one()
        assert first.outcome == "period_closed" and first.input_tokens == 100
    if boundary != "already_renewed":
        await DecisionLedger(db).check_close(ORG, original)
        await renew()
    await drain(db, worker)
    assert len(worker.provider.calls) == 1 + int(boundary != "before_dispatch")
    assert await count(db, Assessment) == 1
    receipt = (await db.scalars(select(Usage))).one()
    assert receipt.status == "settled" and receipt.period_start == start and receipt.settled_at >= start
    assert (await svc.status())["state"] == "RUNNING"
    counts = (
        await db.execute(
            select(UsageRecordModel.period_start, UsageRecordModel.decision_trace_eval_count).where(
                UsageRecordModel.org_id == ORG
            )
        )
    ).all()
    assert dict(counts) == {original: 0, start: 1}
    assert not await count(db, Meter, Meter.reserved != 0)


@pytest.mark.parametrize("removal", ["service", "cascade"])
async def test_project_erasure_during_inference_keeps_only_settled_usage(worker, db_session, seed_trace, removal):
    """Ending a project must not recreate its meter or block the organization's invoice."""
    from sqlalchemy import delete

    from app.infrastructure.db.models import ProjectModel, UsageRecordModel as Record
    from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
    from app.infrastructure.db.repositories.project_repo import ProjectRepository

    db = db_session
    await activate(db, session_enabled=False)
    await seed_trace(input="before", output="first", session_id=None)
    await drain(db, worker)
    assert await count(db, Usage, Usage.status == "settled") == 1
    await seed_trace(input="during", output="late", session_id=None)
    started = []

    async def erase_project():
        async with async_session_factory.begin() as other:
            started.append(await count(other, Usage, Usage.status == "reserved"))
            if removal == "service":
                await ProjectRepository(other).delete_project(PROJECT)
                # Must already be released even if the provider never responds.
                assert await count(other, Usage, Usage.status == "reserved") == 0
            else:
                await other.execute(delete(ProjectModel).where(ProjectModel.id == PROJECT))

    worker.provider.hook = erase_project
    await drain(db, worker)
    assert started == [1] and len(worker.provider.calls) == 2
    for model in (Miner, Meter, Target, Assessment, Finding, Issue, Binding):
        assert await count(db, model) == 0
    assert await count(db, Usage, Usage.status == "settled") == 1
    assert await count(db, Usage, Usage.status == "released", Usage.reservation.is_(None)) == 1
    assert await count(db, Attempt, Attempt.outcome == "superseded", Attempt.input_tokens == 100) == 1
    record = (await db.scalars(select(Record))).one()
    await DecisionLedger(db).check_close(ORG, record.period_start)
    assert record.decision_trace_eval_count == 1 and not record.decision_session_eval_count


async def test_wholly_withheld_reply_blocks_session_without_charging_and_recovers(worker, db_session, seed_trace):
    db = db_session
    await activate(
        db,
        mode="custom",
        metrics=("conversation_completeness",),
        trace_enabled=False,
        excluded_fields=("output.messages.content",),
    )
    await seed_trace(session_id="withheld-reply", input="Book a hotel", output="Booked.")
    closing = await seed_trace(
        session_id="withheld-reply",
        input="Please confirm it.",
        output={"messages": [{"role": "assistant", "content": "withhold this reply"}]},
    )
    await drain(db, worker)
    snapshot = (await db.scalars(select(Target).where(Target.kind == "session"))).one()
    assert snapshot.quality == "unavailable" and snapshot.reason == "missing visible turn"
    assert not worker.provider.calls and not await count(db, Attempt) and not await count(db, Usage)
    await TraceRepository(db).update_trace(closing.trace_id, PROJECT, output="Reservation confirmed.")
    await drain(db, worker)
    assert len(worker.provider.calls) == 1
    assert "withhold this reply" not in worker.provider.calls[0]
    assert await count(db, Usage, Usage.status == "settled", Usage.kind == "session") == 1


async def test_compact_bindings_and_original_objects_return_identical_evidence(worker, db_session, seed_trace):
    import json

    from sqlalchemy import text

    from app.core.miner.manifest import unpack_manifest
    from app.core.miner.views import View
    from app.infrastructure.db.repositories.miner_views_repo import MinerViews
    from app.services.miner_evidence_service import EvidenceService
    from tests.benchmarks.storage import _reference_sizes

    db = db_session
    await activate(db)
    for i in range(4):
        await seed_trace(
            session_id="compact",
            input=f"Book room {i}",
            output="Confirmed",
            spans=[
                build_span_payload(
                    kind="TOOL",
                    name="reserve",
                    input={"room": i, "password": "withheld"},
                    output={"error": "inventory rejected"},
                )
            ],
        )
    await drain(db, worker)
    bindings = (await db.scalars(select(Binding).order_by(Binding.target_id))).all()
    assert len(bindings) == 5
    sample = await _reference_sizes(db)
    assert {row["kind"]: row["samples"] for row in sample} == {"trace": 4, "session": 1}
    assert all(row["compact_bytes"] < row["objects_bytes"] * 0.65 for row in sample)

    async def read(target_id):
        reader = await MinerViews(db, PROJECT, View()).open()
        result = await EvidenceService(reader).node(target_id, filtered=False)
        await reader.verify()
        return result["evidence"]

    originals = {}
    for binding in bindings:
        packed = binding.manifest
        assert packed[0] == "refs-1" and "withheld" not in json.dumps(packed)
        raw = unpack_manifest(packed)
        size, previous = (
            await db.execute(
                text("SELECT pg_column_size(CAST(:packed AS jsonb)), pg_column_size(CAST(:raw AS jsonb))"),
                dict(packed=json.dumps(packed), raw=json.dumps(raw)),
            )
        ).one()
        assert size < previous * 0.65
        assert await read(binding.target_id) == raw
        originals[binding.target_id] = raw
        binding.manifest = raw
    await db.commit()
    db.expire_all()
    for target_id, previous in originals.items():
        assert await read(target_id) == previous
    assert len(worker.provider.calls) == 5 and await count(db, Usage, Usage.status == "settled") == 5
