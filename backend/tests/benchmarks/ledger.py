"""Optional synthetic ledger for timing usage analytics after the map fixture."""

import argparse
import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

from redis import asyncio as redis
from sqlalchemy import select, text

from app.infrastructure.db.models import (
    DecisionUsageModel as Usage,
    MinerMeterModel as Meter,
    SubscriptionModel as Subscription,
    UsageRecordModel as Record,
)
from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
from app.infrastructure.db.repositories.miner_maintenance_repo import compact_attempts, reconcile_meters
from app.services.miner_usage_service import MinerUsage
from tests.benchmarks.dashboard import provision
from tests.benchmarks.miner import engine, sessions, settings, verify_environment


async def seed(project: UUID, count: int):
    """Build a unique, local, paid-plan fixture. No billing or reporting services run."""
    verify_environment()
    headers = await provision(project)
    org = UUID(headers["X-Organization-ID"])
    now = datetime.now(UTC)
    start, end = now - timedelta(days=20), now + timedelta(days=10)
    async with sessions.begin() as db:
        sub = (await db.scalars(select(Subscription).where(Subscription.org_id == org))).one()
        record = (await db.scalars(select(Record).where(Record.org_id == org))).one()
        if (
            sub.stripe_subscription_id != "synthetic_" + str(org)
            or record.billed
            or await db.scalar(select(Usage.scan_id).where(Usage.org_id == org).limit(1))
        ):
            raise ValueError("Only use a fresh, synthetic projection project")
        record.period_start = sub.current_period_start = start
        record.period_end = sub.current_period_end = end
        record.trace_count = count
        record.decision_session_eval_count = count // 10
        record.decision_trace_eval_count = count - count // 10
        db.add(Meter(project_id=project, period_start=start, traces=count - count // 10, sessions=count // 10))
    for low in range(1, count + 1, 20000):
        async with sessions.begin() as db:
            await db.execute(
                text("""
                WITH runs AS (
                    SELECT md5(CAST(CAST(:project AS uuid) AS text)||'/meter/'||n) AS scan,n,
                    CAST(:start AS timestamptz)+n*interval '19 days'/CAST(:total AS integer) AS at
                    FROM generate_series(CAST(:lo AS integer),CAST(:hi AS integer)) n
                ), charged AS (
                    INSERT INTO decision_eval_usage(scan_id,org_id,project_id,kind,source,origin,period_start,
                    period_end,status,reserved_at,settled_at)
                    SELECT scan,:org,:project,CASE WHEN n%10=0 THEN 'session' ELSE 'trace' END,'miner',
                    CASE WHEN n%71=0 THEN 'catch_up' WHEN n%47=0 THEN 'backfill' ELSE 'live' END,
                    :start,:end,'settled',at-interval '1 second',at FROM runs
                    RETURNING scan_id
                )
                INSERT INTO decision_eval_attempts(id,project_id,scan_id,model,bundle,price_revision,period_start,estimated_tokens,
                    input_tokens,latency_ms,cost_nano_usd,outcome,created_at)
                SELECT gen_random_uuid(),:project,scan,'synthetic','synthetic','test',:start,700,600,210,13000,'published',at
                    FROM runs JOIN charged ON scan_id=scan
            """),
                dict(lo=low, hi=min(low + 19999, count), project=project, org=org, start=start, end=end, total=count),
            )
    async with sessions.begin() as db:
        await db.execute(text("ANALYZE decision_eval_usage"))
        await db.execute(text("ANALYZE decision_eval_attempts"))
    print(f"Seeded {count} synthetic events for {project}")


async def refresh(project: UUID):
    """Rebuild the fixture's day summaries, including an upgrade with existing settlements."""
    verify_environment()
    headers = await provision(project)
    org = UUID(headers["X-Organization-ID"])
    async with sessions.begin() as db:
        sub = (await db.scalars(select(Subscription).where(Subscription.org_id == org))).one()
        if sub.stripe_subscription_id != "synthetic_" + str(org):
            raise ValueError("Use only a synthetic projection project")
        ledger = DecisionLedger(db)
        await ledger.rebuild_meter(project, sub.current_period_start)
        traces, sessions_count, reserved = await ledger.balance(project, sub)
        print(f"Ledger {traces} trace, {sessions_count} session, {reserved} reserved")


async def exceptions(project: UUID):
    """Exercise retries, missing receipts and later corrections without changing paid events."""
    verify_environment()
    await provision(project)
    async with sessions.begin() as db:
        count, invalid = (
            await db.execute(
                text("""
            SELECT count(*),count(*) FILTER (WHERE model!='synthetic' OR retry OR outcome!='published')
            FROM decision_eval_attempts WHERE project_id=:project
        """),
                {"project": project},
            )
        ).one()
        if not count or invalid:
            raise ValueError("Run once after seeding a synthetic ledger and before compaction")
        # The first attempt fails, so mark the published call as a retry.
        failed, corrected = (
            await db.execute(
                text("""
            WITH retried AS (
                UPDATE decision_eval_attempts SET retry=true
                WHERE project_id=:project AND hashtextextended(scan_id,0)%71=0
                RETURNING *
            ), extras AS (
                INSERT INTO decision_eval_attempts
                (id,project_id,scan_id,model,bundle,price_revision,period_start,estimated_tokens,
                    input_tokens,latency_ms,cost_nano_usd,outcome,created_at)
                SELECT gen_random_uuid(),:project,scan_id,model,bundle,price_revision,period_start,
                    estimated_tokens,NULL,1500,NULL,'timeout',created_at - interval '2 seconds'
                FROM retried
                UNION ALL
                SELECT gen_random_uuid(),:project,scan_id,model,bundle,price_revision,period_start,
                    estimated_tokens,input_tokens,latency_ms,cost_nano_usd,'corrected',created_at + interval '1 hour'
                FROM decision_eval_attempts WHERE project_id=:project AND hashtextextended(scan_id,7)%113=0
                RETURNING outcome
            ) SELECT count(*) FILTER (WHERE outcome='timeout'),count(*) FILTER (WHERE outcome='corrected') FROM extras
        """),
                {"project": project},
            )
        ).one()
        await db.execute(text("ANALYZE decision_eval_attempts"))
        print(f"Added {failed} timeouts with successful retries and {corrected} corrections on {count} settlements")
    await reconcile(project)


async def reconcile(project: UUID):
    """Independently count raw and archived provider activity and compare the usage response."""
    async with sessions() as db, redis.from_url(settings.REDIS_URL, decode_responses=True) as r:
        report = await MinerUsage(db, r, project).actual()
        result = (
            (
                await db.execute(
                    text("""
            WITH receipts AS (
                SELECT outcome,count(*) AS n,count(*) FILTER(WHERE retry) AS retries,
                    count(*) FILTER(WHERE input_tokens IS NULL) AS unknowns,
                    sum(estimated_tokens) AS estimates,sum(input_tokens) AS tokens,sum(cost_nano_usd) AS cost
                FROM decision_eval_attempts WHERE project_id=:project GROUP BY 1
                UNION ALL
                SELECT outcome,attempts,retries,unknown_usage,estimated_tokens,input_tokens,cost_nano_usd
                FROM decision_attempt_days WHERE project_id=:project
            )
            SELECT sum(n) AS attempts,sum(retries) AS retried,sum(unknowns) AS unknowns,
                sum(estimates) AS estimated_tokens,sum(tokens) AS tokens,sum(cost) AS nano_usd,
                coalesce(sum(n) FILTER(WHERE outcome='timeout'),0) AS failed,
                coalesce(sum(n) FILTER(WHERE outcome='corrected'),0) AS corrected,
                sum(n) FILTER(WHERE outcome='published') AS total_events
            FROM receipts
        """),
                    {"project": project},
                )
            )
            .mappings()
            .one()
        )
        values = {k: int(v) for k, v in result.items()}
        assert all(report[k] == values[k] for k in ("failed", "retried", "corrected", "total_events")), values
        assert values["unknowns"] == values["failed"] == values["retried"]
        assert values["attempts"] == values["total_events"] + values["failed"] + values["corrected"]
        assert values["nano_usd"] == 13000 * (values["total_events"] + values["corrected"])
        assert values["tokens"] == 600 * (values["total_events"] + values["corrected"])
        assert values["estimated_tokens"] == 700 * values["attempts"]
        print(values, flush=True)
        return values


async def compact(project: UUID):
    """Measure retention with the real batched SQL against only the fixture."""
    verify_environment()
    headers = await provision(project)
    org = UUID(headers["X-Organization-ID"])
    async with sessions.begin() as db:
        sub = (await db.scalars(select(Subscription).where(Subscription.org_id == org))).one()
        if sub.stripe_subscription_id != "synthetic_" + str(org) or await db.scalar(
            select(Usage.scan_id).where(Usage.project_id != project).limit(1)
        ):
            raise ValueError("Use only a single synthetic projection project")
        repaired = await reconcile_meters(db)
        print(f"Repaired {repaired} meter projections", flush=True)
    before = await reconcile(project)
    total = 0
    for _ in range(1001):
        async with sessions.begin() as db:
            n = await compact_attempts(db)
            total += n
        if n < 2048:
            break
    assert await reconcile(project) == before
    print(f"Archived {total} simulated provider receipts")


async def main():
    """Populate only the isolated test database."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", type=UUID, required=True)
    parser.add_argument("--rows", type=int, default=1_000_000)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--refresh", action="store_true")
    mode.add_argument("--compact", action="store_true")
    mode.add_argument("--exceptions", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.rows <= 2_000_000:
        parser.error("Use 1 to 2,000,000 synthetic events.")
    try:
        if args.exceptions:
            await exceptions(args.project)
            return
        if args.compact:
            await compact(args.project)
            return
        if not args.refresh:
            await seed(args.project, args.rows)
        await refresh(args.project)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
