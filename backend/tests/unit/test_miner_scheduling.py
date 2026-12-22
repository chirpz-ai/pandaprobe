"""Deterministic fairness and evidence read bounds, independent of PostgreSQL."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.miner.entities import Claim
from app.core.miner.policy import Policy
from app.infrastructure.db.repositories.miner_work_repo import allocate_slots, evidence_batches


def test_share_by_tokens_without_starvation():
    a, b, c = uuid4(), uuid4(), uuid4()
    costs = {a: 4000, b: 12000}
    assert allocate_slots({a: 0, b: 0}, costs, 16) == {a: 12, b: 4}
    assert allocate_slots({a: 99999, b: 0}, costs, 4) == {a: 1, b: 3}
    assert allocate_slots({a: 0, b: 0, c: 0}, {**costs, c: 4000}, 3) == {a: 1, b: 1, c: 1}


def test_byte_limit_handles_mixed_targets_without_dropping_or_reordering():
    policy = Policy(cap=1)
    rows = [
        Claim(uuid4(), uuid4(), i, 1, uuid4(), kind, policy, 1, "live")
        for i, kind in enumerate(["trace"] * 19 + ["session"] * 30 + ["trace", "session", "trace"])
    ]
    batches = list(evidence_batches(rows, 32 * 1024 * 1024))
    assert [c for group in batches for c in group] == rows
    assert max(len(group) for group in batches) <= 7
    assert all(sum(c.kind == "session" for c in group) <= 3 for group in batches)
    with pytest.raises(ValueError):
        list(evidence_batches(rows, 2 * 1024 * 1024))


@pytest.mark.asyncio
@pytest.mark.parametrize("slots", [2, 4, 16])
async def test_available_slots_refill_while_one_request_waits(monkeypatch, slots):
    """Hold a real coroutine until all other leases have been consumed."""
    import asyncio
    from app.registry.settings import settings
    from app.services.miner_worker_service import MinerWorker

    monkeypatch.setattr(settings, "MINER_WORKER_CONCURRENCY", slots)
    worker = MinerWorker(None, None, provider=AsyncMock())
    gate = asyncio.Event()
    total = 5 * slots
    policy = Policy(cap=200)
    pending = [Claim(uuid4(), uuid4(), i, 1, uuid4(), "trace", policy, 1, "live") for i in range(total)]
    started, ended, batches = set(), set(), []

    async def claim(limit):
        assert 0 < limit <= slots
        result = pending[:limit]
        del pending[:limit]
        return result

    async def load(batch):
        batches.append(len(batch))
        return {c.target_id: (c.target_id, [], False) for c in batch}

    async def process(c, target, evidence):
        assert c.target_id == target and target not in started
        started.add(target)
        if target == 0:
            await gate.wait()
        else:
            await asyncio.sleep(0)
        ended.add(target)

    monkeypatch.setattr(worker.work, "claim", claim)
    monkeypatch.setattr(worker.work, "load", load)
    monkeypatch.setattr(worker, "prepare", lambda c, t, *_: (t, None))
    monkeypatch.setattr(worker, "process", process)
    async with asyncio.timeout(3):
        async with asyncio.TaskGroup() as tasks:
            while pending:
                await worker.fill_slots(tasks)
                assert len(worker._active) <= slots
            while len(ended) < total - 1:
                await asyncio.sleep(0)
            assert 0 in started and 0 not in ended
            worker.stopping = True
            assert await worker.fill_slots(tasks) == 0
            gate.set()
    assert started == ended == set(range(total))
    assert max(batches) <= 7
    assert not worker._active


@pytest.mark.asyncio
@pytest.mark.parametrize("slots", [1, 16])
async def test_stall_requires_uninterrupted_full_occupancy(monkeypatch, slots):
    """Keep every slot but one blocked and refill the last after success and failure."""
    import asyncio
    from types import SimpleNamespace

    from app.infrastructure.queue import miner
    from app.registry.settings import settings
    from app.services import miner_worker_service

    now = 0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(miner, "time", clock)
    monkeypatch.setattr(miner_worker_service, "time", clock)
    monkeypatch.setattr(settings, "MINER_WORKER_CONCURRENCY", slots)
    monkeypatch.setattr(settings, "MINER_WORKER_STALL_GRACE_SECONDS", 300)
    worker = miner_worker_service.MinerWorker(None, None, provider=AsyncMock())
    progress = miner._Progress(worker=worker)
    gates = [asyncio.Event() for _ in range(slots + 2)]
    pending = [Claim(uuid4(), uuid4(), i, 1, uuid4(), "trace", Policy(cap=100), 1, "live") for i in range(len(gates))]

    async def claim(limit):
        batch = pending[:limit]
        del pending[:limit]
        return batch

    async def load(batch):
        return {c.target_id: (None, [], False) for c in batch}

    async def process(c, target, evidence):
        await gates[c.target_id].wait()
        if c.target_id == slots:
            raise RuntimeError("simulated failure")

    def advance(seconds):
        nonlocal now
        now += seconds
        progress.last_heartbeat = now
        return progress.status()

    monkeypatch.setattr(worker.work, "claim", claim)
    monkeypatch.setattr(worker.work, "load", load)
    monkeypatch.setattr(worker, "prepare", lambda *_: (None, None))
    monkeypatch.setattr(worker, "process", process)
    async with asyncio.timeout(3):
        async with asyncio.TaskGroup() as tasks:
            assert await worker.fill_slots(tasks, slots - 1) == slots - 1
            assert advance(3600) == (200, b"ok")  # Idle or one free slot.
            assert await worker.fill_slots(tasks) == 1
            for index in (slots - 1, slots):
                await asyncio.sleep(0)  # Let each newly scheduled task reach its gate.
                assert advance(299) == (200, b"ok")
                assert advance(1) == (503, b"all evaluation slots stalled")
                assert all(not t.done() and not t.cancelling() for t in worker._active)
                gates[index].set()
                while len(worker._active) == slots:
                    await asyncio.sleep(0)
                assert advance(0) == (200, b"ok")
                assert await worker.fill_slots(tasks) == 1
            assert advance(299) == (200, b"ok")
            # A cancellation initiated elsewhere also frees a slot.
            next(iter(worker._active)).cancel()
            while len(worker._active) == slots:
                await asyncio.sleep(0)
            assert advance(600) == (200, b"ok")
            for gate in gates:
                gate.set()
    assert worker.slots_full_since is None and not worker._active


@pytest.mark.asyncio
async def test_writer_queue_is_project_local_and_releases_idle_keys():
    """A hot project cannot monopolize the pool with its waiting writers."""
    import asyncio
    import gc
    from app.services.miner_worker_service import MinerWorker

    worker = MinerWorker(None, None, provider=AsyncMock())
    p, q = uuid4(), uuid4()
    order = []

    async def write(i):
        async with worker._write_turn(p):
            order.append(i)
            await asyncio.sleep(0)

    async with asyncio.timeout(2):
        async with asyncio.TaskGroup() as jobs:
            async with worker._write_turn(p):
                for i in range(20):
                    jobs.create_task(write(i))
                await asyncio.sleep(0)
                # Holding p doesn't affect q or another replica.
                async with worker._write_turn(q), MinerWorker(None, None, provider=AsyncMock())._write_turn(p):
                    assert not order
    assert order == list(range(20))
    gc.collect()
    assert not worker._writes
