"""Projected and raw queries must agree, including repairs that lost their source generation."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.miner.views import View
from app.infrastructure.db.engine import async_session_factory
from app.infrastructure.db.models import MinerRollupModel as Rollup
from app.infrastructure.db.repositories import miner_inbox_repo
from app.infrastructure.db.repositories.miner_issues_repo import IssueRepository
from app.infrastructure.db.repositories.miner_maintenance_repo import repair_rollups
from app.infrastructure.db.repositories.miner_views_repo import MinerViews
from app.infrastructure.db.repositories.trace_repo import TraceRepository
from app.registry.settings import settings
from .test_miner_worker import activate, synthetic_worker, PROJECT, drain


async def read(**filters):
    async with async_session_factory() as db:
        reader = await MinerViews(db, PROJECT, View(**filters)).open()
        overview = await reader.overview()
        issues = await IssueRepository(reader).ranked(50)
        await reader.verify()
        overview.pop("lag_seconds")
        return overview, issues["items"]


async def test_utc_rollup_partial_edges_move_delete_and_pagination(worker, db_session, seed_trace):
    await activate(db_session)
    origin = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=6)
    traces = []
    for i in range(10):
        start = origin + timedelta(minutes=i * 30)
        traces.append(
            await seed_trace(
                input="Room",
                output="No",
                release="r" + str(i % 3),
                started_at=start,
                ended_at=start + timedelta(seconds=2),
                session_id=None,
                environment=None,
            )
        )
    await drain(db_session, worker)
    filters = [
        {},
        dict(start=origin + timedelta(minutes=5), end=origin + timedelta(hours=4, minutes=30)),
        dict(start=origin, end=origin + timedelta(hours=1)),
        dict(quality="flagged"),
        dict(start=origin + timedelta(hours=5)),
        dict(release="r1"),
    ]
    raw = [await read(**f) for f in filters]
    assert raw[0][0]["assessed"] == 10 and raw[1][0]["eligible"] == 8
    assert raw[0][1][0]["affected"] == raw[0][1][0]["eligible"] == 10
    assert await repair_rollups(async_session_factory) == 5
    assert (await repair_rollups(async_session_factory)) == 0
    assert raw == [await read(**f) for f in filters]
    repo = TraceRepository(db_session)
    await repo.update_trace(traces[0].trace_id, PROJECT, started_at=origin + timedelta(hours=7))
    await db_session.commit()
    moved = await read(**filters[2])
    assert moved[0]["eligible"] == 1 and moved[1][0]["affected"] == 1
    assert await repair_rollups(async_session_factory) == 2
    assert moved == await read(**filters[2])
    await repo.delete_trace(traces[1].trace_id, PROJECT)
    await db_session.commit()
    assert (await read(**filters[2]))[0]["eligible"] == 0
    await repair_rollups(async_session_factory)
    assert (await read(**filters[2]))[1] == []


async def test_concurrent_insert_during_repair_keeps_hour_invalid(worker, db_session, seed_trace, monkeypatch):
    await activate(db_session)
    now = datetime.now(UTC)
    await seed_trace(session_id=None, started_at=now)
    original = miner_inbox_repo.materialize

    async def race(db, where, data):
        await original(db, where, data)
        await seed_trace(session_id=None, started_at=now)

    monkeypatch.setattr(miner_inbox_repo, "materialize", race)
    assert await repair_rollups(async_session_factory) == 1
    assert await db_session.scalar(select(Rollup.dirty))
    assert (await read())[0]["eligible"] == 2
    monkeypatch.setattr(miner_inbox_repo, "materialize", original)
    assert await repair_rollups(async_session_factory) == 1
    assert (await read())[0]["eligible"] == 2


async def test_high_cardinality_hours_are_not_truncated(worker, db_session, seed_trace, monkeypatch):
    await activate(db_session)
    now = datetime.now(UTC)
    for i in range(5):
        await seed_trace(name=f"agent-{i}", input="x", output="y", session_id=None, started_at=now)
    await drain(db_session, worker)
    before = await read()
    monkeypatch.setattr(miner_inbox_repo, "MAX_GROUPS", 3)
    await repair_rollups(async_session_factory)
    assert (await db_session.scalar(select(Rollup.counts)))["overflow"] is True
    assert before == await read()


async def test_filtered_cells_match_raw_examples_controls_ages_and_intersections(
    worker, db_session, seed_trace, monkeypatch
):
    from app.infrastructure.db.repositories import miner_facets_repo

    # Admit all 32 scans in one burst without waiting for the default 25 permits to refill.
    monkeypatch.setattr(settings, "MINER_ORG_RPM", 600)
    await activate(db_session, cap=100)
    origin = datetime.now(UTC).replace(minute=17, second=0, microsecond=0) - timedelta(days=6)

    async def fetch(**params):
        async with async_session_factory() as db:
            reader = await MinerViews(db, PROJECT, View(**params)).open()
            repo = IssueRepository(reader)
            page = await repo.ranked(50)
            examples = [await repo.detail(item["id"]) for item in page["items"]]
            counts = await reader.overview()
            counts.pop("lag_seconds")
            await reader.verify()
        return counts, page, examples

    for failure in [True, False]:
        for version in range(2):
            for i in range(16):
                if (i < (2 + 2 * version)) != failure:
                    continue
                when = origin + timedelta(days=version, minutes=i * 12)
                await seed_trace(
                    input="request",
                    output="reply",
                    name="travel",
                    environment="prod",
                    release="r" + str(version),
                    started_at=when,
                    ended_at=when + timedelta(seconds=2),
                    session_id=None,
                    metadata={"miner.language": "en", "miner.segment": "loyal"},
                )
            worker.provider.low = failure
            await drain(db_session, worker)
    raw = await fetch()
    assert raw[0]["assessed"] == 32
    c = raw[2][0]["comparison"]
    assert c["current_matched"] == 15 and c["baseline_matched"] == 15 and c["dimensions"] == ["language", "segment"]
    assert c["recurrence"] == "observed" and c["excess_flags"] == 2
    filters = [
        {"release": "r1", "environment": "prod"},
        {"metric": "answer_relevancy,task_completion", "workflow": "travel"},
        {"quality": "flagged", "start": origin + timedelta(minutes=10), "end": origin + timedelta(days=1, hours=2)},
        {"quality": "waiting"},
        {"issue": raw[1]["items"][0]["id"]},
        {"spec": raw[0]["scorers"][0]["spec"], "policy_version": 1, "provider_revision": ""},
    ]
    expected = [await fetch(**v) for v in filters]
    assert await repair_rollups(async_session_factory) == 8
    assert raw == await fetch()
    assert expected == [await fetch(**v) for v in filters]
    # A dirty edge must neither invalidate nor replace a clean inner hour.
    await seed_trace(
        input="A",
        output="B",
        started_at=origin + timedelta(hours=1),
        session_id=None,
        release="r1",
        environment="prod",
    )
    mixed = await fetch(**filters[0])
    assert mixed[0]["counts"]["waiting"] == 1
    await repair_rollups(async_session_factory)
    assert mixed == await fetch(**filters[0])
    monkeypatch.setattr(miner_facets_repo, "MAX_READ", 1)
    assert mixed == await fetch(**filters[0])


async def test_cell_cardinality_is_an_exact_fallback(worker, db_session, seed_trace, monkeypatch):
    from app.infrastructure.db.repositories import miner_facets_repo

    await activate(db_session)
    now = datetime.now(UTC)
    for i in range(4):
        await seed_trace(input="Room", output="no", name="a" + str(i), started_at=now, release="r0")
    await drain(db_session, worker)
    expected = await read(release="r0")
    monkeypatch.setattr(miner_facets_repo, "MAX_CELLS", 2)
    await repair_rollups(async_session_factory)
    assert (await db_session.scalar(select(Rollup.counts)))["cells"] is None
    assert expected == await read(release="r0")


async def test_monitoring_uses_only_complete_captured_hours_and_closed_loss_dimensions(worker, db_session, seed_trace):
    from app.infrastructure.db.repositories.miner_telemetry_repo import detection_page, database_health, project_ref
    from app.infrastructure.db.models import MinerTargetModel as Target
    from sqlalchemy import update

    await activate(db_session, session_enabled=False)
    # Old enough for both sides of a possible rollover while the test runs.
    when = datetime.now(UTC) - timedelta(hours=3)
    await seed_trace(input="Private capture", output="Synthetic answer", started_at=when, session_id=None)
    await drain(db_session, worker)
    late = await seed_trace(input="More private data", started_at=when, session_id=None)
    await db_session.execute(
        update(Target)
        .where(Target.trace_id == late.trace_id)
        .values(quality="unavailable", reason="User-supplied text", due_at=None)
    )
    await db_session.commit()
    cursor, (gap,) = await detection_page(db_session, page_size=1)
    assert cursor == PROJECT and gap["incomplete_hours"] == 1
    assert await detection_page(db_session, after=cursor, page_size=1) == (None, [])
    assert (await database_health(db_session))["older_dirty_hours"] >= 1
    assert await repair_rollups(async_session_factory) == 1
    cursor, (report,) = await detection_page(db_session)
    assert cursor is None and report["project_ref"] == project_ref(PROJECT)
    assert report["kind"] == "trace" and report["baseline"]["coverage"] == 0.5
    assert report["baseline"]["unassessed_by_reason"] == {"other": 1}
    assert "Private" not in str(report) and "User-supplied" not in str(report)
    assert report["alerts"] == []
    summary = await db_session.scalar(select(Rollup.counts))
    assert "User-supplied" not in str(summary) and summary["loss"] == {"other": 1}
    overview, _ = await read(quality="unavailable")
    assert overview["unassessed"] == {"other": 1}
    assert "User-supplied" not in str(overview)


async def test_repair_version_upgrade_and_reclaim_abandoned_hours(worker, db_session, seed_trace):
    from app.infrastructure.db.repositories.miner_rollups_repo import FORMAT
    from sqlalchemy import update

    db = db_session
    await activate(db, session_enabled=False)
    await seed_trace(input="request", output="reply", session_id=None)
    await drain(db, worker)
    assert await repair_rollups(async_session_factory) == 1
    assert await db.scalar(select(Rollup.format_version)) == FORMAT
    # Simulate an older projection on upgrade, then an abandoned rebuild.
    old = {"v": FORMAT - 1, "versions": [["old", None, "unused", 1, 99, "old"]], "cells": [["old"]]}
    await db.execute(update(Rollup).values(format_version=FORMAT - 1, counts=old))
    await db.commit()
    before = await read(provider_revision="")
    assert before[0]["scorers"][0]["assessed"] == 1
    assert await repair_rollups(async_session_factory) == 1
    assert await read(provider_revision="") == before
    now = datetime.now(UTC)
    await db.execute(
        update(Rollup).values(
            format_version=0, repair_after=now + timedelta(minutes=2), counts={"v": 0, "token": "dead"}
        )
    )
    await db.commit()
    assert await repair_rollups(async_session_factory) == 0
    assert (await read())[0]["assessed"] == 1
    await db.execute(update(Rollup).values(repair_after=now - timedelta(minutes=1)))
    await db.commit()
    assert await repair_rollups(async_session_factory) == 1
    assert await db.scalar(select(Rollup.format_version)) == FORMAT
    assert await db.scalar(select(Rollup.repair_after)) is None
    assert (await read())[0]["assessed"] == 1


async def test_pause_only_rebuilds_hours_with_unstarted_work(worker, db_session, seed_trace):
    from app.core.miner.policy import Mutation
    from .test_miner_worker import ACTOR

    svc = await activate(db_session)
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=8)
    await seed_trace(input="Find hotel", output="Done", started_at=hour)
    await drain(db_session, worker)
    later = hour + timedelta(hours=4)
    await seed_trace(input="Book hotel", output="Pending", started_at=later, session_id="also-queued")
    assert await repair_rollups(async_session_factory) == 3
    assert (await read())[0]["queued"] == 1
    await svc.mutate("pause", Mutation(expected_version=1), "pause", ACTOR)
    await db_session.commit()
    assert set((await db_session.execute(select(Rollup.kind, Rollup.bucket).where(Rollup.dirty))).all()) == {
        ("trace", later),
        ("session", later),
    }
    overview = (await read())[0]
    assert overview["assessed"] == 1 and overview["queued"] == 0 and overview["counts"]["unavailable"] == 1
    assert (await read(kind="session"))[0]["queued"] == 0
    assert await repair_rollups(async_session_factory) == 2
    assert overview == (await read())[0]


async def test_split_only_invalidates_hours_containing_moved_memberships(worker, db_session, seed_trace):
    from app.core.miner.views import Review
    from app.infrastructure.db.models import MinerTargetModel as Target
    from .test_miner_worker import ACTOR

    await activate(db_session)
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=8)
    for i in range(4):
        await seed_trace(input="Find hotel", output="Done", started_at=hour + timedelta(hours=i))
    await drain(db_session, worker)
    assert await repair_rollups(async_session_factory) == 4
    reader = await MinerViews(db_session, PROJECT, View()).open()
    repo = IssueRepository(reader)
    item = (await repo.ranked(1))["items"][0]
    assert item["affected"] == 4
    target = await db_session.scalar(select(Target).where(Target.source_at == hour))
    await repo.review(
        item["id"],
        Review(
            action="split", expected_revision=item["revision"], targets=(target.id,), reason="separate investigation"
        ),
        "split",
        ACTOR,
    )
    await db_session.commit()
    assert (await db_session.scalars(select(Rollup.bucket).where(Rollup.dirty))).all() == [hour]
    calculated = await read()
    assert await repair_rollups(async_session_factory) == 1
    assert calculated == await read()


async def test_metric_coverage_distinct_counts_reasons_and_filters(worker, db_session, seed_trace):
    """A skipped check is absent from its denominator even on an otherwise assessed task."""
    from app.api.v1.miner_schemas import Overview
    from .factories import build_span_payload

    await activate(db_session)
    when = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
    common = dict(session_id=None, started_at=when, release="v2", environment="production")
    await seed_trace(
        **common,
        input="Book a hotel",
        output="Confirmed",
        spans=[
            build_span_payload(
                kind="TOOL", name="reserve", input={"city": "Paris"}, output={"error": "inventory rejected"}
            )
        ],
    )
    await seed_trace(**common)
    await drain(db_session, worker)
    worker.provider.low = False
    await seed_trace(**common, input="What time is it?", output="Noon")
    await drain(db_session, worker)
    await seed_trace(**common, input="Another request", output="Waiting")

    async def coverage(**filters):
        async with async_session_factory() as db:
            reader = await MinerViews(db, PROJECT, View(**filters)).open()
            value = Overview.model_validate(await reader.overview())
            assert value.eligible == value.assessed + sum(value.unassessed.values())
            assert all(c.flagged <= c.assessed <= value.assessed for c in value.checks.values())
            return value.checks, value.unassessed

    filters = [
        {},
        dict(release="v2"),
        dict(environment="production"),
        dict(quality="waiting"),
        dict(quality="flagged"),
        dict(quality="passed"),
    ]
    before = [await coverage(**f) for f in filters]
    checks, causes = before[0]
    assert sum(causes.values()) == 2 and causes["pending"] == 1
    assert checks["answer_relevancy"].assessed == 2
    assert checks["task_completion"].flagged == 1
    assert checks["argument_correctness"].assessed == 1
    assert "faithfulness" not in checks
    assert before[0] == before[1] == before[2]
    assert before[3] == ({}, {"pending": 1})
    assert "argument_correctness" not in before[5][0]
    assert await repair_rollups(async_session_factory) == 1
    assert before == [await coverage(**f) for f in filters]
    assert len(worker.provider.calls) == 2


async def test_closed_world_histogram_reuses_only_exact_unchanged_hours(
    worker,
    db_session,
    seed_trace,
    monkeypatch,
):
    """Live arrivals, issue changes, partial hours, correction, deletion and repair match fresh SQL."""
    import json
    import struct

    from sqlalchemy import func, update

    from app.infrastructure.db.models import MinerIssueModel as Issue, MinerTargetModel as Target
    from app.infrastructure.db.repositories import miner_views_repo
    from app.infrastructure.db.repositories.miner_repo import invalidate
    from app.infrastructure.redis.miner_cache import ProjectionCache

    db = db_session
    await activate(db, session_enabled=False)
    origin = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=9)
    traces = []
    for hour in (0, 0, 1, 2, 3, 3, 5, 6):
        at = origin + timedelta(hours=hour, minutes=len(traces) + 1)
        traces.append(
            await seed_trace(
                input="Booking",
                output="No",
                started_at=at,
                ended_at=at + timedelta(seconds=1),
                session_id=None,
                release="alpha" if hour % 2 else "beta",
            )
        )
    await drain(db, worker)
    await repair_rollups(async_session_factory)
    monkeypatch.setattr(miner_views_repo, "POINT_LIMIT", 1)
    original = ProjectionCache.get
    reads = []

    async def record(cache):
        result = await original(cache)
        if cache.client:
            reads.append((cache.key, result is not None))
        return result

    monkeypatch.setattr(ProjectionCache, "get", record)

    async def check(**scope):
        reads.clear()
        view = View(**scope)
        cached = await (await MinerViews(db, PROJECT, view, worker.limiter.client).open()).tile(0, 0, 0)
        direct = await MinerViews(db, PROJECT, view).open()
        fresh = await direct.tile(0, 0, 0)
        assert cached == fresh
        start = 4 + struct.unpack("<I", cached[:4])[0]
        info = json.loads(cached[4:start])
        assert info["aggregate"]
        assert info["total"] == await db.scalar(select(func.count()).select_from(Target).where(*direct.filters()))
        return cached[start:]

    first = await check()
    assert len(reads) == 2 and not reads[1][1]
    key = reads[1][0]
    await seed_trace(input="New booking", session_id=None)
    second = await check()
    assert first != second and reads[1] == (key, True)
    # An issue's current representative can change because of an edit in
    # another hour. No representative data may be frozen with the bins.
    await db.execute(update(Issue).values(features=Issue.features.op("||")({"success_claim": True})))
    await invalidate(db, PROJECT)
    await db.commit()
    assert second != await check()
    assert reads[1] == (key, True)
    await check(start=origin + timedelta(minutes=1, seconds=30), end=origin + timedelta(hours=3, minutes=5))
    assert len(reads) == 2 and reads[1][0] != key
    await check(release="beta")
    assert len(reads) == 1
    repo = TraceRepository(db)
    await repo.update_trace(traces[2].trace_id, PROJECT, started_at=origin + timedelta(hours=8))
    await db.commit()
    await check()
    assert reads[1][0] != key
    await drain(db, worker)
    await repair_rollups(async_session_factory)
    await check()
    assert reads[1][0] != key
    await repo.delete_trace(traces[0].trace_id, PROJECT)
    await db.commit()
    await check()
    assert reads[1][0] != key
    await repair_rollups(async_session_factory)
    await invalidate(db, PROJECT)
    await db.commit()
    await check()
    assert reads[1][0] != key

    # A closed contribution above the cardinality cap reverts to direct SQL,
    # even after the compact fallback marker is reused by a newer snapshot.
    monkeypatch.setattr(miner_views_repo.miner_density_repo, "MAX_BINS", 0)
    limited = origin + timedelta(hours=2)
    before = await check(start=limited)
    fallback, hit = reads[1]
    assert not hit
    await invalidate(db, PROJECT)
    await db.commit()
    assert before == await check(start=limited)
    assert reads[1] == (fallback, True)
