"""Real repository mutations, project fencing, and authorization without external calls."""

import json
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select, func

from app.core.miner.policy import Policy, Mutation
from tests.miner_approval import approved
from app.infrastructure.db.models import MinerTargetModel as Target, ProjectModel
from app.infrastructure.db.repositories.trace_repo import TraceRepository
from app.infrastructure.db.repositories.billing_repo import BillingRepository
from app.registry.settings import settings
from app.registry.exceptions import AuthorizationError, ConflictError, ValidationError
from app.registry.constants import SubscriptionPlan
from app.services.miner_service import MinerService

from .factories import build_span_payload
from .conftest import TEST_PROJECT_ID as PROJECT, TEST_ORG_ID as ORG

ACTOR = uuid4()


@pytest.fixture
def control(db_session):
    return MinerService(db_session, PROJECT)


async def start(svc, **settings):
    return await svc.mutate("start", await approved(svc, Policy(cap=20, **settings)), "activate", ACTOR)


def test_dispatch_cli_shares_the_database_across_invocations(db_session):
    """An operator can stop and resume from separate processes with only database settings."""
    assert (settings.POSTGRES_HOST, settings.POSTGRES_PORT, settings.POSTGRES_DB) == (
        "localhost",
        5433,
        "pandaprobe_test_db",
    )
    env = {"APP_ENV": "test", **{k: str(v) for k, v in settings if k.startswith("POSTGRES_")}}

    def run(*args, expected_exit=0):
        result = subprocess.run(
            [sys.executable, "-m", "scripts.miner_dispatch", *args],
            cwd=Path(__file__).resolve().parents[2],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == expected_exit, result.stderr
        return json.loads(result.stdout) if expected_exit == 0 else None

    assert not run()["suspended"]
    stopped = run("suspend")
    assert stopped["suspended"]
    run("resume", "--expected-revision", str(stopped["revision"] - 1), expected_exit=2)
    assert run("status") == stopped
    resumed = run("resume", "--expected-revision", str(stopped["revision"]))
    assert not resumed["suspended"] and resumed["revision"] > stopped["revision"]


async def test_atomic_capture_move_cascade_and_coalescing(db_session, control, seed_trace):
    await seed_trace(session_id=None)
    await start(control)
    tr = await seed_trace(session_id="session-a")
    repo = TraceRepository(db_session)
    assert await db_session.scalar(select(func.count()).select_from(Target)) == 2
    await repo.update_trace(tr.trace_id, PROJECT, session_id="session-b")
    await repo.batch_update_tags(PROJECT, [tr.trace_id], add_tags=["new"])
    await db_session.commit()
    nodes = list(await db_session.scalars(select(Target).execution_options(populate_existing=True)))
    assert len(nodes) == 3
    assert next(n for n in nodes if n.kind == "trace").generation == 3
    assert {n.session_id: n.generation for n in nodes if n.kind == "session"} == {"session-a": 2, "session-b": 2}
    await repo.delete_trace(tr.trace_id, PROJECT)
    assert await db_session.scalar(select(func.count()).select_from(Target)) == 1


async def test_policy_consent_replay_pause_and_restore(db_session, control, seed_trace):
    with pytest.raises(ValidationError):
        await control.mutate("start", Mutation(expected_version=0), "no", ACTOR)
    assert await start(control) == await start(control)
    with pytest.raises(ConflictError):
        await control.mutate("pause", Mutation(expected_version=1), "activate", ACTOR)
    with pytest.raises(ConflictError):
        await control.mutate("pause", Mutation(expected_version=0), "pause", ACTOR)
    await seed_trace(session_id=None)
    assert (await control.mutate("pause", Mutation(expected_version=1), "pause", ACTOR))["state"] == "PAUSED"
    await seed_trace(session_id=None)
    await control.mutate("resume", Mutation(expected_version=2), "resume", ACTOR)
    assert not await db_session.scalar(select(Target.id).where(Target.due_at.is_not(None)))
    assert (await control.mutate("stop", Mutation(expected_version=3), "stop", ACTOR))["state"] == "DISABLED"
    assert (await control.mutate("start", Mutation(expected_version=4), "restart", ACTOR))["version"] == 5


async def test_revocation_requires_explicit_resume(db_session, control, seed_trace):
    await start(control)
    await seed_trace()
    billing = BillingRepository(db_session)
    await billing.update_subscription(ORG, plan=SubscriptionPlan.HOBBY)
    with pytest.raises(AuthorizationError):
        await control.mutate("resume", Mutation(expected_version=2), "denied", ACTOR)
    await billing.update_subscription(ORG, plan=SubscriptionPlan.STARTUP)
    assert (await control.status())["state"] == "PAUSED"
    assert not await db_session.scalar(select(Target.id).where(Target.due_at.is_not(None)))


async def test_trace_and_span_conflict_cannot_cross_owners(db_session, control, seed_trace):
    await start(control)
    other = uuid4()
    db_session.add(ProjectModel(id=other, name="Another", org_id=ORG))
    await db_session.commit()
    tr = await seed_trace(spans=[build_span_payload(name="tool")])
    repo = TraceRepository(db_session)
    with pytest.raises(ConflictError):
        await repo.upsert_trace(tr.model_copy(update={"project_id": other, "name": "overwrite"}))
    await db_session.rollback()
    forged = tr.model_copy(update={"project_id": other, "trace_id": uuid4()})
    forged.spans = [tr.spans[0].model_copy(update={"trace_id": forged.trace_id})]
    with pytest.raises(ConflictError):
        await repo.upsert_trace(forged)
    await db_session.rollback()
    assert (await repo.get_trace(tr.trace_id, PROJECT)).name == tr.name
    assert not await db_session.scalar(select(Target.id).where(Target.project_id == other))


async def test_upsert_batches_streaming_spans_without_losing_previous_fields(db_session, control, seed_trace):
    """An SDK may send many new spans, duplicate IDs and partial updates together."""
    await start(control)
    trace = await seed_trace(
        session_id="a",
        tags=["before"],
        input="Hotel",
        output={"answer": True},
        spans=[
            build_span_payload(
                name="search",
                input="Hotel",
                output={"count": 1},
                metadata={"before": True},
                model="unit",
                cost={"total": 0.5},
            )
        ],
    )
    repo = TraceRepository(db_session)
    original = trace.spans[0]
    batch = [original.model_copy(update={"span_id": uuid4()}) for _ in range(520)]
    partial = original.model_copy(
        update={"name": "updated", "metadata": {"now": 1}, "input": None, "output": None, "cost": None}
    )
    batch[4] = partial
    batch[6] = partial.model_copy(update={"name": "final", "metadata": {"last": True}})
    await repo.upsert_trace(
        trace.model_copy(update={"session_id": "b", "spans": batch, "tags": ["after"], "input": None, "output": None})
    )
    await db_session.commit()
    result = await repo.get_trace(trace.trace_id, PROJECT)
    assert result and result.session_id == "b"
    assert result.input == "Hotel" and result.output == {"answer": True}
    assert set(result.tags) == {"before", "after"}
    assert len(result.spans) == 519
    edited = next(s for s in result.spans if s.span_id == original.span_id)
    assert edited.name == "final"
    assert edited.input == original.input and edited.output == original.output
    assert edited.cost == original.cost
    assert edited.metadata == {"before": True, "now": 1, "last": True}
    targets = list(await db_session.scalars(select(Target)))
    assert {t.session_id: t.generation for t in targets if t.kind == "session"} == {"a": 2, "b": 1}
    assert [t.generation for t in targets if t.kind == "trace"] == [2]


async def test_session_only_concurrent_moves_fence_every_previous_session(db_session, control, seed_trace):
    """All transactions start from the same source. No intermediate session can stay current."""
    import asyncio
    from app.infrastructure.db.engine import async_session_factory

    await start(control, mode="custom", trace_enabled=False, metrics=("conversation_completeness",))
    trace = await seed_trace(session_id="initial")

    async def move(name):
        async with async_session_factory.begin() as db:
            await TraceRepository(db).upsert_trace(trace.model_copy(update={"session_id": name}))

    names = [f"s{i}" for i in range(8)]
    await asyncio.gather(*(move(name) for name in names))
    active = (await TraceRepository(db_session).get_trace(trace.trace_id, PROJECT)).session_id
    assert active in names
    sessions = list(await db_session.scalars(select(Target)))
    assert len(sessions) == 9 and all(t.kind == "session" for t in sessions)
    assert {t.session_id: t.generation for t in sessions} == {
        name: 1 if name == active else 2 for name in ["initial", *names]
    }


@pytest.mark.parametrize("trigger", ["new", "edit", "spans", "tags"])
async def test_paused_project_preserves_tracing_and_requires_resume(
    control,
    seed_trace,
    db_session,
    trigger,
):
    await start(control)
    existing = await seed_trace(session_id=None)
    other = await seed_trace(session_id=None)
    repo = TraceRepository(db_session)
    await control.mutate("pause", Mutation(expected_version=1), "pause", ACTOR)
    await db_session.commit()
    if trigger == "new":
        new = await seed_trace(session_id=None, input="captured locally")
        assert (await repo.get_trace(new.trace_id, PROJECT)).input == "captured locally"
        assert not await db_session.scalar(select(Target.id).where(Target.trace_id == new.trace_id))
    elif trigger == "edit":
        await repo.update_trace(existing.trace_id, PROJECT, output="edited")
    elif trigger == "spans":
        await repo.add_spans(existing.trace_id, PROJECT, [])
    else:
        await repo.batch_update_tags(PROJECT, [existing.trace_id], add_tags=["private"])
    await db_session.commit()
    first = await control.status()
    assert first["state"] == "PAUSED" and first["reason"] is None and first["gap_start"]
    await seed_trace(session_id=None)
    assert (await control.status())["version"] == first["version"] == 2
    assert (await control.status())["gap_start"] == first["gap_start"]
    assert await repo.get_trace(other.trace_id, PROJECT)
    await control.mutate("resume", Mutation(expected_version=2), "resume", ACTOR)
    await db_session.commit()
    assert not await db_session.scalar(select(Target.id).where(Target.due_at.is_not(None)))
    new = await seed_trace(session_id=None)
    assert await db_session.scalar(
        select(Target.id).where(Target.trace_id == new.trace_id, Target.due_at.is_not(None))
    )


async def test_serial_writer_commits_each_task_and_discards_failed_capture(db_session, control, monkeypatch):
    import asyncio
    from sqlalchemy import text
    from app.infrastructure.queue import trace_writer as writer
    from app.infrastructure.db.models import TraceModel
    from .factories import build_trace_payload

    await start(control)
    await db_session.commit()
    monkeypatch.setattr(settings, "TRACE_WORKER_REUSE_CONNECTION", True)
    monkeypatch.setattr(settings, "CELERY_TASK_ALWAYS_EAGER", False)
    monkeypatch.setattr(writer, "_process", None)
    monkeypatch.setattr(writer, "_writer", None)
    payload = build_trace_payload(project_id=PROJECT, input="request", output="reply", session_id="test")
    failed = build_trace_payload(project_id=PROJECT, session_id="test", spans=[build_span_payload(trace_id=uuid4())])

    def ingest():
        writer.enable_writer()

        async def identity():
            async with writer._writer.sessions() as session:
                return await session.scalar(text("select pg_backend_pid()"))

        try:
            writer.write_trace(payload, None)
            pid = writer._writer.runner.run(identity())
            writer.write_trace(payload, None)
            assert writer._writer.runner.run(identity()) == pid
            with pytest.raises(ConflictError):
                writer.write_trace(failed, None)
            assert writer._writer is None
            writer.write_trace(payload, None)
            assert writer._writer.runner.run(identity()) != pid
        finally:
            writer.close_writer()

    await asyncio.to_thread(ingest)
    assert not await db_session.get(TraceModel, failed["trace_id"])
    assert list(await db_session.scalars(select(Target.generation).where(Target.project_id == PROJECT))) == [3, 3]


async def test_paused_project_keeps_both_sessions_invalidated(db_session, control, seed_trace):
    """Moving a turn during a pause must invalidate both session identities."""
    await start(control, mode="custom", trace_enabled=False, metrics=("conversation_completeness",))
    trace = await seed_trace(session_id="before")
    await seed_trace(session_id="after")
    await control.mutate("pause", Mutation(expected_version=1), "pause", ACTOR)
    await db_session.commit()
    repo = TraceRepository(db_session)
    await repo.upsert_trace(trace.model_copy(update={"session_id": "after"}))
    await db_session.commit()
    assert (await repo.get_trace(trace.trace_id, PROJECT)).session_id == "after"
    status = await control.status()
    assert status["state"] == "PAUSED" and status["gap_start"]
    targets = list(await db_session.scalars(select(Target)))
    assert {t.session_id for t in targets} == {"before", "after"}
    assert all(t.generation == 2 and not t.due_at and t.quality == "stale" for t in targets)


async def test_revocation_waits_for_inflight_capture_then_abandons_it(control, db_session):
    """A concurrent trace must never reappear as approved work after reactivation."""
    import asyncio
    from sqlalchemy import text
    from app.core.traces.entities import Trace
    from app.infrastructure.db.engine import async_session_factory
    from .factories import build_trace_payload

    await start(control)
    await db_session.commit()
    started = asyncio.Event()
    revoker_pid = None

    async def revoke():
        nonlocal revoker_pid
        async with async_session_factory.begin() as db:
            revoker_pid = await db.scalar(text("SELECT pg_backend_pid()"))
            started.set()
            await BillingRepository(db).update_subscription(ORG, plan=SubscriptionPlan.HOBBY)

    async with asyncio.timeout(12):
        async with asyncio.TaskGroup() as group:
            async with async_session_factory.begin() as writer:
                trace = Trace.model_validate(build_trace_payload(project_id=PROJECT, session_id="held"))
                await TraceRepository(writer).upsert_trace(trace)
                revocation = group.create_task(revoke())
                await started.wait()
                # Wait for the real database lock instead of guessing a race window.
                while not await writer.scalar(
                    text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": revoker_pid}
                ):
                    assert not revocation.done()
                    await asyncio.sleep(0.01)
    targets = list(await db_session.scalars(select(Target)))
    assert len(targets) == 2 and all(t.quality == "stale" and not t.due_at for t in targets)
    await BillingRepository(db_session).update_subscription(ORG, plan=SubscriptionPlan.STARTUP)
    status = await control.status()
    assert status["state"] == "PAUSED"
    await control.mutate("resume", Mutation(expected_version=status["version"]), "renewed", ACTOR)
    assert not await db_session.scalar(select(Target.id).where(Target.due_at.is_not(None)))
