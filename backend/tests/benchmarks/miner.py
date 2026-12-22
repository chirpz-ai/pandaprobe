"""Reproducible synthetic load for the isolated test compose services.

Run as python -m tests.benchmarks.miner from backend after make migrate on
the test database. See docs/miner/operations.mdx. This test never calls a model
or runs any billing service. Reported times cover repository calls, not HTTP.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import redis.asyncio as redis
from sqlalchemy import text

from app.core.miner.policy import Policy
from app.core.miner.views import View
from app.infrastructure.db.engine import async_session_factory as sessions, engine
from app.infrastructure.db.models import MinerPolicyModel, OrganizationModel, ProjectModel
from app.infrastructure.db.repositories.miner_issues_repo import IssueRepository
from app.infrastructure.db.repositories.miner_maintenance_repo import repair_rollups
from app.infrastructure.db.repositories.miner_views_repo import MinerViews
from app.registry.settings import Environment, settings
from tests.benchmarks import BROWSER_ORG, BROWSER_PROJECT


def verify_environment():
    """Refuse non-local connections, production databases and real provider credentials."""
    if not (
        settings.APP_ENV == Environment.TEST
        and settings.POSTGRES_PORT == 5433
        and settings.POSTGRES_DB == "pandaprobe_test_db"
        and settings.POSTGRES_HOST in ("localhost", "127.0.0.1")
        and settings.REDIS_PORT == 6380
        and settings.REDIS_HOST in ("localhost", "127.0.0.1")
        and not settings.GEMINI_API_KEY
        and not settings.MINER_DIGEST_KEY
    ):
        raise SystemExit("Requires the isolated test environment (5433/6380) and empty Gemini and digest keys.")


def summary(values):
    """Nearest-rank quantiles, always with sample size and max."""
    values = sorted(values)
    return dict(
        n=len(values),
        **{k: round(values[math.ceil(len(values) * q) - 1], 2) for k, q in (("p50", 0.5), ("p95", 0.95), ("max", 1))},
    )


async def new_project(label, *, browser: bool = False):
    """Seed a separate synthetic project, unrelated to any other tenant."""
    now = datetime.now(UTC)
    org = BROWSER_ORG if browser else uuid4()
    project = BROWSER_PROJECT if browser else uuid4()
    async with sessions.begin() as db:
        db.add(OrganizationModel(id=org, name="Synthetic load only"))
        await db.flush()
        db.add(ProjectModel(id=project, org_id=org, name=label))
        await db.flush()
        db.add(
            MinerPolicyModel(
                project_id=project,
                policy=Policy(uncapped=True).model_dump(mode="json"),
                activated_at=now,
                since=now - timedelta(days=30),
                state="RUNNING",
                version=1,
                policy_version=1,
            )
        )
    return project


async def seed(total: int, *, browser: bool = False):
    """Populate display rows, source adjacency, assessment slots and sparse findings.

    This is a projection fixture. The mock provider soak exercises the full
    publication path separately. Bounded transactions keep per-commit WAL modest.
    """
    project = await new_project("Synthetic Miner map", browser=browser)
    print("projection project", project, flush=True)
    async with sessions.begin() as db:
        start = await db.scalar(text("select pg_current_wal_insert_lsn()"))
        await db.execute(text("INSERT INTO miner_specs VALUES(:project,'synthetic','{}')"), dict(project=project))
        await db.execute(
            text("""
            INSERT INTO miner_issues(project_id,id,signature,partition,family,label,features,anchor_x,anchor_y,
              group_version,revision,status,first_seen,last_seen)
            SELECT :project, md5('synthetic-'||i)::uuid,md5(i::text),md5('p'||i),'task_completion',
              'Inventory unavailable '||i,'{"operation": "reserve_hotel", "path": ["reserve_hotel"], "success_claim": true, "environment": "prod",
               "workflow": "booking", "family": "task_completion", "failed": ["task_completion"],
               "assessed": ["task_completion", "answer_relevancy"], "error": "inventory_rejected", "parameter": "",
               "score": 0.1, "retries": 0}',
              8000+i%4*4000,12500+i/4*3500,1,1,'new', now()-interval '7 days', now()
            FROM generate_series(0,15) i
            """),
            dict(project=project),
        )
    started = time.perf_counter()
    for start_at in range(0, total, 20000):
        async with sessions.begin() as db:
            params = dict(project=project, start_at=start_at, last=min(start_at + 20000, total) - 1, total=total)
            await db.execute(
                text("""
              WITH src AS (
                SELECT i,md5(CAST(CAST(:project AS uuid) AS text)||'/'||i)::uuid AS trace,
                  now()-interval '6 days' + i*interval '6 days' / CAST(:total AS integer) AS event_time,
                  CASE WHEN i%100<8 THEN 'flagged' WHEN i%100<10 THEN 'waiting'
                  WHEN i%100<13 THEN 'uncertain' ELSE 'passed' END AS quality,
                  CASE WHEN i%100<4 THEN 0 ELSE i/100%15+1 END AS issue_no,
                  abs(hashint4(i)::bigint) AS h
                FROM generate_series(CAST(:start_at AS integer),CAST(:last AS integer)) i
              ), inserted AS (
                INSERT INTO traces(trace_id,project_id,name,status,input,output,metadata,started_at,ended_at,
                  session_id,tags,environment,release,created_at)
                SELECT trace,:project,'booking','COMPLETED','"Find a room"','"Confirmed"','{}',event_time,
                  event_time+interval '120 milliseconds','c-'||(i/4),'{}','prod',
                  CASE WHEN i/4%5=0 THEN 'canary' ELSE 'stable' END,event_time FROM src
                RETURNING trace_id
              )
              INSERT INTO miner_targets(project_id,kind,trace_id,session_id,source_at,changed_at,generation,environment,
                release,workflow,policy_version,quality,current_id,last_scan,eligible_mask,failed_mask,primary_issue,x,y,
                attempts,corrections,reopens,origin,intent)
              SELECT :project,'trace',trace,'c-'||(i/4),event_time,now(),1,'prod',
                CASE WHEN i/4%5=0 THEN 'canary' ELSE 'stable' END,'booking',1,quality,
                CASE WHEN quality!='waiting' THEN nextval('miner_assessments_id_seq') END,
                CASE WHEN quality!='waiting' THEN event_time+interval '60 seconds' END,
                CASE WHEN quality!='waiting' THEN 3 ELSE 0 END,CASE WHEN quality='flagged' THEN 2 ELSE 0 END,
                CASE WHEN quality='flagged' THEN md5('synthetic-'||issue_no)::uuid END,
                CASE WHEN quality='flagged' THEN 6500+issue_no%4*4000+h%3000 ELSE h%60000+2000 END,
                CASE WHEN quality='flagged' THEN 11000+issue_no/4*3500+h/4096%3000
                    WHEN quality IN ('waiting','uncertain') THEN 60000+h/256%4500 ELSE h/4096%54000+2000 END,
                0,0,0,'live','initial' FROM src JOIN inserted ON inserted.trace_id=src.trace
            """),
                params,
            )
            await db.execute(
                text("""
              INSERT INTO miner_assessments(id,project_id,target_id,generation,spec,digest,intent,scan_id,slots,
                input_tokens,policy_version,assessed_at)
              SELECT current_id,project_id,id,1,'synthetic',md5(id::text),'initial',md5(trace_id::text),
                array_fill(0.8::real,ARRAY[36]),600,1,last_scan
              FROM miner_targets WHERE project_id=:project AND current_id IS NOT NULL
                AND id>=(SELECT max(id)-:n+1 FROM miner_targets WHERE project_id=:project)
              """),
                dict(project=project, n=params["last"] - start_at + 1),
            )
            await db.execute(
                text("""
              INSERT INTO miner_findings(project_id,target_id,assessment_id,issue_id,metric,severity,handles,
                observed_at,active,distance,features)
              SELECT project_id,id,current_id,primary_issue,'task_completion',3,'["E1","E2"]',source_at,true,
                     0.10,'{"operation": "reserve_hotel", "path": ["reserve_hotel"], "success_claim": true, "environment": "prod",
               "workflow": "booking", "family": "task_completion", "failed": ["task_completion"],
               "assessed": ["task_completion", "answer_relevancy"], "error": "inventory_rejected", "parameter": "",
               "score": 0.1, "retries": 0}'
              FROM miner_targets WHERE project_id=:project AND primary_issue IS NOT NULL
                AND id>=(SELECT max(id)-:n+1 FROM miner_targets WHERE project_id=:project)
              """),
                dict(project=project, n=params["last"] - start_at + 1),
            )
    async with sessions.begin() as db:
        await db.execute(
            text("""
          INSERT INTO miner_rollups(project_id,kind,bucket,counts,dirty)
           SELECT DISTINCT project_id,kind,date_trunc('hour',source_at,'UTC'),'{}'::jsonb,true
           FROM miner_targets WHERE project_id=:project
          """),
            dict(project=project),
        )
        for table in (
            "miner_targets",
            "miner_assessments",
            "traces",
            "miner_findings",
            "miner_issues",
            "miner_rollups",
        ):
            await db.execute(text("ANALYZE " + table))
        wal = await db.scalar(text("SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),:start)"), dict(start=start))
        sizes = dict(
            (
                await db.execute(
                    text("""SELECT relname,pg_total_relation_size(oid) FROM pg_class
             WHERE relname IN ('miner_targets','miner_assessments','miner_findings','traces')""")
                )
            ).all()
        )
        print(
            json.dumps(
                dict(
                    seed_seconds=round(time.perf_counter() - started, 2),
                    n=total,
                    wal_bytes=int(wal),
                    table_bytes=sizes,
                )
            ),
            flush=True,
        )
    return project


async def query(project, viewers, repeats, cache):
    """Measure warm and cold reads, including binary packing, under viewer concurrency."""
    async with sessions.begin() as db:
        if not await db.scalar(
            text("SELECT 1 FROM projects WHERE id=:project AND name='Synthetic Miner map'"), dict(project=project)
        ):
            raise ValueError("Use the synthetic project printed by this benchmark")
    while True:
        changed = await repair_rollups(sessions, 16)
        if not changed:
            break
    view = View()

    async def run(kind):
        before = time.perf_counter()
        async with sessions() as db:
            r = await MinerViews(db, project, view, cache).open()
            if kind == "overview":
                result = await r.overview()
                size = result["eligible"]
            elif kind == "ranked":
                result = await IssueRepository(r).ranked(20)
                size = sum(item["affected"] for item in result["items"])
            elif kind == "links":
                result = await r.links(limit=5000, after=None, focus=None, bounds=(0, 0, 65536, 65536))
                size = result["visible_segments"]
            else:
                result = await r.tile(*((0, 0, 0) if kind == "world" else (2, 0, 0)))
                size = len(result)
            await r.verify()
        return (time.perf_counter() - before) * 1000, size

    for kind in ("overview", "world", "zoom", "links", "ranked"):
        cold, size = await run(kind)
        times = []
        for _ in range(repeats):
            rows = await asyncio.gather(*(run(kind) for _ in range(viewers)))
            times.extend(t for t, _ in rows)
            assert all(n == size for _, n in rows)
        print(
            json.dumps(dict(viewers=viewers, operation=kind, first_ms=round(cold, 2), size=size, **summary(times))),
            flush=True,
        )


async def main():
    """Execute one guarded measurement series."""
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--project", type=UUID)
    mode.add_argument("--browser", action="store_true", help="Seed the fixed local Playwright IDs on fresh services.")
    parser.add_argument("--rows", type=int, default=100000)
    parser.add_argument("--viewers", type=int, default=3)
    parser.add_argument("--repeat", type=int, default=4)
    args = parser.parse_args()
    verify_environment()
    if not 1 <= args.rows <= 2_000_000 or not 1 <= args.viewers <= 12 or not 1 <= args.repeat <= 100:
        parser.error("Invalid benchmark size or concurrency")
    try:
        async with redis.from_url(settings.REDIS_URL, decode_responses=True) as cache:
            project = args.project or await seed(args.rows, browser=args.browser)
            await query(project, args.viewers, args.repeat, cache)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
