"""Concurrent permits and project rotation across distinct organizations."""

import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta
from dataclasses import replace
from uuid import uuid4

from sqlalchemy import func, select, update

from app.core.miner.entities import Claim
from app.core.miner.policy import Mutation, Policy
from tests.miner_approval import approved
from app.core.traces.entities import Trace
from app.infrastructure.db.models import (
    MinerTargetModel as Target,
    OrganizationModel,
    ProjectModel,
    DecisionUsageModel as Usage,
)
from app.infrastructure.db.repositories.billing_repo import BillingRepository
from app.infrastructure.db.repositories.trace_repo import TraceRepository
from app.infrastructure.redis.miner import FACTOR, CIRCUIT, MAX_DISPATCH_DELAY
from app.registry.constants import SubscriptionPlan
from app.registry.settings import settings
from app.services.miner_service import MinerService
from .test_miner_worker import synthetic_worker, PROJECT, ORG, ACTOR, activate, drain


async def test_multiple_organizations_and_independent_workers(worker, db_session):
    db = db_session
    next_org = uuid4()
    next_project = uuid4()
    sibling = uuid4()
    db.add(OrganizationModel(id=next_org, name="Second organization"))
    await db.flush()
    db.add_all(
        [
            ProjectModel(id=sibling, org_id=ORG, name="Sibling"),
            ProjectModel(id=next_project, org_id=next_org, name="Neighbor"),
        ]
    )
    await db.flush()
    billing = BillingRepository(db)
    sub = await billing.create_subscription(
        org_id=next_org, plan=SubscriptionPlan.STARTUP, stripe_subscription_id="sub_test_two"
    )
    await billing.create_usage_record(next_org, sub.current_period_start, sub.current_period_end)
    for project in (PROJECT, sibling, next_project):
        svc = MinerService(db, project)
        await svc.mutate(
            "start",
            await approved(svc, Policy(uncapped=True, session_enabled=False)),
            "setup",
            ACTOR,
        )
        for i in range(8):
            await TraceRepository(db).upsert_trace(
                Trace(
                    trace_id=uuid4(),
                    project_id=project,
                    name="dispatch",
                    session_id="shared",
                    status="COMPLETED",
                    input=f"query {i}",
                    output="Done",
                    started_at=datetime.now(UTC),
                )
            )
    await db.execute(
        update(Target).values(
            due_at=datetime.now(UTC) - timedelta(seconds=1), changed_at=datetime.now(UTC) - timedelta(hours=1)
        )
    )
    await db.commit()
    first = await worker.work.claim(8)
    assert Counter(c.org_id for c in first) == {ORG: 4, next_org: 4}
    assert Counter(c.project_id for c in first) == {PROJECT: 2, sibling: 2, next_project: 4}
    second, third = await asyncio.gather(worker.work.claim(4), worker.work.claim(4))
    claims = first + second + third
    assert len(claims) >= 12 and len({c.target_id for c in claims}) == len(claims)
    await MinerService(db, PROJECT).mutate("pause", Mutation(expected_version=1), "pause", ACTOR)
    await db.commit()
    loaded = await worker.work.load(claims)
    await asyncio.gather(*(worker.process(c, *worker.prepare(c, *loaded[c.target_id])) for c in claims))
    rows = list(await db.scalars(select(Usage).where(Usage.status == "settled")))
    assert len(rows) == len([c for c in claims if c.project_id != PROJECT])
    assert {(r.org_id, r.project_id) for r in rows} == {(ORG, sibling), (next_org, next_project)}


async def test_limiter_global_per_org_and_contract_faults(worker, monkeypatch):
    limiter = worker.limiter
    monkeypatch.setattr(settings, "MINER_PROVIDER_RPM", 12)
    c = Claim(PROJECT, ORG, 1, 1, uuid4(), "trace", Policy(uncapped=True), 1, "live")
    other = replace(c, org_id=uuid4(), project_id=uuid4(), lease=uuid4())
    results = await asyncio.gather(*(limiter.acquire(replace(c, lease=uuid4()), 100) for _ in range(12)))
    assert Counter(r.reason for r in results) == {None: 1, "provider_rate": 11}
    assert (await limiter.acquire(other, 100)).reason == "provider_rate"
    await limiter.client.flushdb()
    monkeypatch.setattr(settings, "MINER_PROVIDER_RPM", 12000)
    monkeypatch.setattr(settings, "MINER_ORG_RPM", 12)
    assert not (await limiter.acquire(c, 100)).reason
    assert (await limiter.acquire(replace(c, project_id=uuid4()), 100)).reason == "organization_rate"
    assert not (await limiter.acquire(other, 100)).reason
    await limiter.complete(c, 100, 40, "rate_limit")
    balance = await limiter.client.hget(limiter._keys(c)[1], "tokens")
    await limiter.complete(c, 100, 40)
    assert await limiter.client.hget(limiter._keys(c)[1], "tokens") == balance
    assert int(await limiter.client.get(FACTOR)) < 100
    assert (await limiter.acquire(replace(c, origin="backfill"), 100)).reason == "provider_circuit"
    await limiter.client.flushdb()
    monkeypatch.setattr(settings, "MINER_ORG_RPM", 300)
    for _ in range(5):
        item = replace(c, lease=uuid4())
        assert not (await limiter.acquire(item, 100, "one")).reason
        await limiter.complete(item, 100, None, "invalid_response", "one")
    assert not await limiter.client.exists(CIRCUIT)
    assert (await limiter.acquire(other, 100, "one")).reason == "bundle_circuit"
    assert not (await limiter.acquire(other, 100, "two")).reason
    await limiter.complete(other, 100, 90, bundle="two")
    assert (await limiter.acquire(c, 100, "one")).reason == "bundle_circuit"
    await limiter.client.delete(limiter._keys(c, "one")[10])  # advance past cooldown
    probe = replace(c, lease=uuid4())
    assert not (await limiter.acquire(probe, 100, "one")).reason
    assert (await limiter.acquire(c, 100, "one")).reason == "bundle_circuit"
    await limiter.complete(probe, 100, 110, bundle="one")
    assert not (await limiter.acquire(c, 100, "one")).reason
    await limiter.cancel(c, 100, "one")
    for _ in range(5):
        item = replace(c, lease=uuid4())
        assert not (await limiter.acquire(item, 100, "one")).reason
        await limiter.complete(item, 100, None, "timeout", "one")
    assert await limiter.client.ttl(CIRCUIT) > 0
    assert (await limiter.acquire(other, 100, "two")).reason == "provider_circuit"


async def test_healthy_uncapped_activity_continues_above_allowance(worker, db_session, seed_trace):
    from app.infrastructure.db.models import UsageRecordModel as Record
    from app.infrastructure.queue.miner import report_health

    await activate(db_session, cap=None, uncapped=True)
    await db_session.execute(update(Record).where(Record.org_id == ORG).values(trace_count=200000))
    await db_session.commit()
    for i in range(3):
        await seed_trace(input=f"request {i}", output="ok", session_id="paid")
    await drain(db_session, worker)
    assert len(worker.provider.calls) == 4
    record = await db_session.scalar(select(Record).where(Record.org_id == ORG))
    assert record.decision_trace_eval_count == 3 and record.decision_session_eval_count == 1
    await report_health()


async def test_cancelled_before_dispatch_refunds_permit_once(worker, db_session, seed_trace, monkeypatch):
    from .test_miner_worker import activate, drain
    from unittest.mock import AsyncMock

    await activate(db_session, requests_per_minute=1)
    await seed_trace(input="Check", output="OK")
    monkeypatch.setattr(worker, "authorize", AsyncMock(return_value=False))
    (rejected,) = await drain(db_session, worker)
    assert not worker.provider.calls
    limiter = worker.limiter
    await limiter.cancel(rejected, 1000)
    assert float(await limiter.client.hget(limiter._keys(rejected)[2], "req")) == 1
    assert not (await limiter.acquire(replace(rejected, lease=uuid4()), 1000)).reason
    assert (await limiter.acquire(replace(rejected, lease=uuid4()), 1000)).reason == "project_rate"


async def test_strict_rolling_window_and_exact_refunds(worker, monkeypatch):
    limiter = worker.limiter
    client = limiter.client
    c = Claim(PROJECT, ORG, 1, 1, uuid4(), "trace", Policy(uncapped=True), 1, "live")
    monkeypatch.setattr(settings, "MINER_PROVIDER_TPM", 1000)
    assert not (await limiter.acquire(c, 900)).reason
    await limiter.complete(c, 900, 975)
    await limiter.complete(c, 900, 1)
    assert (await limiter.capacity())["tokens_remaining"] == 25
    # Refilling a short burst does not extend a hard rolling allowance.
    key = limiter._keys(c)[0]
    await client.hset(key, mapping={"tokens": 1000, "req": 100})
    item = replace(c, lease=uuid4())
    denied = await limiter.acquire(item, 100)
    assert denied.reason == "provider_rate" and 0 < denied.delay <= 61 + MAX_DISPATCH_DELAY
    assert (await limiter.capacity())["requests_last_minute"] == 1
    # Entries from the preceding minute age out before the next dispatch.
    for bucket in limiter._keys(c)[:3]:
        await client.hset(bucket, "cursor", int((await client.time())[0]) - 61 - MAX_DISPATCH_DELAY)
    assert (await limiter.capacity())["tokens_remaining"] == 1000
    assert not (await limiter.acquire(item, 100)).reason
    await limiter.cancel(item, 100)
    await limiter.cancel(item, 100)
    await limiter.complete(item, 100, 1024)
    assert (await limiter.capacity())["tokens_last_minute"] == 0
    assert (await limiter.capacity())["requests_last_minute"] == 0


async def test_assigned_org_terms_are_shared_across_projects(worker, db_session, monkeypatch):
    import pytest
    from app.registry.settings import MinerThroughput
    from app.registry.exceptions import ValidationError

    override = MinerThroughput(requests_per_minute=900, input_tokens_per_minute=2400)
    monkeypatch.setattr(settings, "MINER_ORG_LIMITS", {ORG: override})
    with pytest.raises(ValidationError, match="900"):
        await activate(db_session, requests_per_minute=901)
    await db_session.rollback()
    await activate(db_session, requests_per_minute=700)
    c = Claim(PROJECT, ORG, 1, 1, uuid4(), "trace", Policy(cap=1, requests_per_minute=700), 1, "live")
    assert not (await worker.limiter.acquire(c, 2000)).reason
    await worker.limiter.complete(c, 2000, 2050)
    neighbor = replace(c, lease=uuid4(), project_id=uuid4())
    assert (await worker.limiter.acquire(neighbor, 2000)).reason == "organization_rate"
    assert not (await worker.limiter.acquire(replace(neighbor, org_id=uuid4()), 2000)).reason


async def test_malformed_answer_is_scoped_no_charge(worker, db_session, seed_trace):
    from app.infrastructure.llm.decisions import DecisionError

    svc = await activate(db_session)
    for _ in range(6):
        await seed_trace(input="x", output="y")
        worker.provider.error = DecisionError("invalid_response", tokens=321)
        await drain(db_session, worker)
    status = await svc.status()
    assert status["reason"] == "bundle_circuit"
    assert len(worker.provider.calls) == 5
    assert not await db_session.scalar(select(Usage.scan_id).where(Usage.status == "settled"))
    worker.provider.error = None
    await seed_trace(input="x", output="y", session_id="can-score")
    await drain(db_session, worker)
    assert await db_session.scalar(select(Usage.scan_id).where(Usage.status == "settled", Usage.kind == "session"))


async def test_delayed_authorization_keeps_project_budget_and_retry_slot(worker, db_session, seed_trace, monkeypatch):
    from app.infrastructure.db.models import DecisionAttemptModel as Attempt, MinerMeterModel as Meter

    svc = await activate(db_session, cap=1, requests_per_minute=1)
    await seed_trace(input="Check", output="OK")
    with monkeypatch.context() as patch:
        # Expire the handoff just after SQL commit without changing Redis time.
        patch.setattr("app.services.miner_worker_service.MAX_DISPATCH_DELAY", 0)
        await drain(db_session, worker)
    assert not worker.provider.calls
    capacity = await worker.limiter.capacity()
    assert capacity["requests_last_minute"] == capacity["tokens_last_minute"] == 0
    target = await db_session.scalar(select(Target))
    assert not target.lease and not target.authorized_at and target.attempts == 0
    assert target.reason == "dispatch_delayed" and target.due_at and not target.current_id
    assert not await db_session.scalar(select(Attempt))
    assert (await db_session.scalar(select(Meter))).reserved == 0
    assert (await db_session.scalar(select(Usage))).status == "released"
    assert (await svc.status())["reason"] == "dispatch_delayed"
    await drain(db_session, worker)
    assert len(worker.provider.calls) == 1
    assert not (await db_session.scalar(select(Attempt))).retry
    assert (await db_session.scalar(select(Usage).execution_options(populate_existing=True))).status == "settled"


async def test_redis_window_covers_latest_possible_dispatch(worker, monkeypatch):
    limiter = worker.limiter
    client = limiter.client
    monkeypatch.setattr(settings, "MINER_PROVIDER_TPM", 100)
    claim = Claim(PROJECT, ORG, 1, 1, uuid4(), "trace", Policy(uncapped=True), 1, "live")
    # Simulate a reservation made just before the last minute, which could
    # have dispatched inside it. A second crossing still fits the guard.
    now = int((await client.time())[0])
    old = now - 61
    await client.hset(
        limiter._keys(claim)[0],
        mapping={
            "cursor": old,
            "calls": 1,
            "spent": 100,
            f"n{old}": 1,
            f"u{old}": 100,
        },
    )
    capacity = await limiter.capacity()
    assert capacity["requests_last_minute"] == 0 and capacity["tokens_remaining"] == 0
    assert (await limiter.acquire(claim, 100)).reason == "provider_rate"


async def test_same_project_inference_stays_parallel_and_another_project_can_checkout(
    worker, db_session, seed_trace, monkeypatch
):
    """An authorization waits in the local FIFO before reserving a permit or connection."""
    from app.infrastructure.db.engine import async_session_factory
    from app.infrastructure.db.models import MinerPolicyModel as Miner

    await activate(db_session)
    for index in range(3):
        await seed_trace(input=f"Task {index}", output="Result")
    await db_session.execute(update(Target).values(due_at=datetime.now(UTC) - timedelta(seconds=1)))
    await db_session.commit()
    started = asyncio.Event()
    original = worker.authorize
    dispatched = asyncio.Barrier(3)
    permits = 0

    async def delayed(c, *args):
        nonlocal permits
        permits += 1
        if permits == 1:
            started.set()
            await release.wait()
        return await original(c, *args)

    monkeypatch.setattr(worker, "authorize", delayed)
    worker.provider.hook = dispatched.wait
    release = asyncio.Event()
    async with asyncio.timeout(10):
        processing = asyncio.create_task(worker.run_once(3))
        try:
            await started.wait()
            # Let all three coroutines attempt to enter the dispatch path.
            for _ in range(3):
                await asyncio.sleep(0)
            async with async_session_factory.begin() as free:
                assert (await free.get(Miner, PROJECT)).state == "RUNNING"
            assert permits == 1 and (await worker.limiter.capacity())["requests_last_minute"] == 1
        finally:
            release.set()
            await processing
    assert permits == len(worker.provider.calls) == 3
    assert len((await db_session.scalars(select(Usage).where(Usage.status == "settled"))).all()) == 3


async def test_locked_target_is_recovered_after_the_lock_clears(worker, db_session, seed_trace):
    """A skipped, expired lease stays in PostgreSQL for a later pass."""
    db = db_session
    await activate(db, session_enabled=False)
    await seed_trace(input="Request", output="Done", session_id=None)
    await db.execute(update(Target).values(due_at=func.now()))
    await db.commit()
    (claim,) = await worker.work.claim(1)
    await db.execute(update(Target).where(Target.lease == claim.lease).values(expires_at=func.now()))
    await db.commit()

    async with db.begin():
        locked = select(Target.lease).where(Target.id == claim.target_id)
        assert await db.scalar(locked.with_for_update()) == claim.lease
        async with asyncio.timeout(3):
            await worker.work.recover(1)
        assert await db.scalar(locked) == claim.lease
        assert await db.scalar(select(Target.attempts).where(Target.id == claim.target_id)) == 0

    await worker.work.recover(1)
    assert await worker.run_once(1) == 1
    assert await worker.run_once(1) == 0
    assert len(worker.provider.calls) == 1
    assert (await db.scalars(select(Usage.status))).all() == ["settled"]


async def test_claim_fence_waits_for_policy_before_target_and_rereads_both(worker, db_session, seed_trace):
    """A pause that already owns the policy must be able to supersede the claim."""
    from sqlalchemy import text
    from app.infrastructure.db.engine import async_session_factory
    from app.infrastructure.db.models import MinerPolicyModel as Miner
    from app.infrastructure.db.repositories.miner_work_repo import locked_target

    await activate(db_session)
    await seed_trace(input="Task", output="Done")
    await db_session.execute(update(Target).values(due_at=func.now()))
    await db_session.commit()
    (claim,) = await worker.work.claim(1)
    started = asyncio.Future()

    async def authorize():
        async with async_session_factory.begin() as db:
            started.set_result(await db.scalar(text("SELECT pg_backend_pid()")))
            return await locked_target(db, claim)

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        async with async_session_factory.begin() as db:
            policy = await db.get(Miner, PROJECT, with_for_update=True)
            writer = tasks.create_task(authorize())
            pid = await started
            # Do not rely on an arbitrary sleep to establish the lock order.
            while not await db.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid}):
                await asyncio.sleep(0.01)
            target = await db.scalar(select(Target).where(Target.id == claim.target_id).with_for_update(nowait=True))
            assert target.lease == claim.lease
            policy.state = "PAUSED"
            policy.version += 1
            target.lease = target.expires_at = target.due_at = None
        reread, absent = await writer
        assert reread.state == "PAUSED" and reread.version == claim.version + 1
        assert absent is None
    assert not worker.provider.calls


async def test_history_turns_survive_idle_gaps_and_single_slot_refills(worker, db_session, seed_trace):
    """A decaying token balance cannot represent the number of grants since the last history turn."""
    from app.infrastructure.db.engine import async_session_factory
    from app.infrastructure.db.models import MinerPolicyModel as Miner
    from app.infrastructure.db.repositories.miner_work_repo import MinerWorkRepository

    db = db_session
    await activate(db, session_enabled=False, cap=None, uncapped=True)
    for n in range(23):
        await seed_trace(input=f"Request {n}", output="Done", session_id=None)
    targets = list(await db.scalars(select(Target.id).order_by(Target.id)))
    now = datetime.now(UTC)
    await db.execute(update(Target).values(due_at=now - timedelta(seconds=5)))
    await db.execute(update(Target).where(Target.id.in_(targets[:3])).values(origin="backfill"))
    await db.commit()
    order = []
    schedulers = [worker.work, MinerWorkRepository(async_session_factory)]
    for i in range(20):
        # Turn once per minute on a small capacity worker. Live work is
        # always eligible, with three older history targets ready too.
        await db.execute(update(Miner).values(scheduled_at=now - timedelta(minutes=1)))
        await db.commit()
        (claim,) = await schedulers[i % 2].claim(1)
        order.append(claim.origin)
    assert order == (["live"] * 9 + ["backfill"]) * 2
    # Spare capacity is available immediately, without nine empty claims.
    assert [c.origin for c in await worker.work.claim(5)] == ["backfill", "live", "live"]
    assert await db.scalar(select(Miner.history_turn).where(Miner.project_id == PROJECT)) == 3
