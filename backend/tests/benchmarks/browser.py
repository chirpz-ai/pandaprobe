"""Local cross-stack Miner fixture on isolated PostgreSQL 5433 and Redis 6380.

Serve only the Miner management router on loopback for the opt-in Playwright
contract test. No customer IdP, external analytics, Gemini or billing access.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid5

import redis.asyncio as redis
import uvicorn
from fastapi import Request, Response
from sqlalchemy import func, select

from app.api import dependencies
from app.core.miner.policy import Policy
from app.core.traces.entities import Trace
from app.infrastructure.auth.development import DevelopmentAdapter
from app.infrastructure.db.models import (
    MinerPolicyModel,
    MinerTargetModel,
    OrganizationModel,
    ProjectModel,
    TraceModel,
)
from app.infrastructure.db.repositories.miner_maintenance_repo import repair_rollups
from app.infrastructure.db.repositories.trace_repo import TraceRepository
from app.infrastructure.queue.miner import _housekeeping
from app.infrastructure.redis.client import close_redis_pool
from app.infrastructure.redis.miner import RateLimiter
from app.infrastructure.redis.miner_health import pulse
from app.main import app
from app.services.miner_service import MinerService
from app.services.miner_worker_service import MinerWorker
from tests.benchmarks import BROWSER_ORG as ORG, BROWSER_PROJECT as PROJECT
from tests.benchmarks.dashboard import provision
from tests.benchmarks.gallery import TravelSimulator, drain_journeys, write_journeys
from tests.benchmarks.miner import engine, sessions, settings, verify_environment
from tests.benchmarks.workers import Simulator, record
from tests.miner_approval import approved

EMPTY = UUID("00000000-0000-4000-a000-000000000003")


async def populate(population: int | None = None):
    """Create two synthetic projects and run a real worker with an offline simulator."""
    verify_environment()
    if population:
        settings.MINER_ORG_RPM = 12000
        settings.MINER_ORG_TPM = 9_600_000
        settings.MINER_WORKER_CONCURRENCY = 24
    async with sessions.begin() as db:
        org = await db.get(OrganizationModel, ORG)
        if org and org.name != "Synthetic load only":
            raise RuntimeError("Expected a disposable test schema.")
        if not org:
            db.add(OrganizationModel(id=ORG, name="Synthetic load only"))
            await db.flush()
            db.add_all(
                [
                    ProjectModel(id=PROJECT, org_id=ORG, name="travel-assistant"),
                    ProjectModel(id=EMPTY, org_id=ORG, name="inventory-agent"),
                ]
            )
    await provision(PROJECT)
    policy = Policy(
        cap=2 * population if population else 1200,
        trace_quiet_seconds=1,
        trust_session_close=True,
        requests_per_minute=12000 if population else 300,
    )
    async with sessions.begin() as db:
        active = await db.get(MinerPolicyModel, PROJECT)
        if not active:
            svc = MinerService(db, PROJECT)
            await svc.mutate(
                "start",
                await approved(svc, policy),
                "browser-seed",
                ORG,
            )
            active = await db.get(MinerPolicyModel, PROJECT)
        elif Policy.model_validate(active.policy) != policy:
            raise RuntimeError("Start with a fresh test schema when changing fixture sizes.")
        elif not population:
            return
    if population:
        await write_journeys(PROJECT, population, active.activated_at)
    else:
        for i in range(20):
            await record(PROJECT, i)
    async with redis.from_url(settings.REDIS_URL, decode_responses=True) as client:
        with (
            patch.object(settings, "GEMINI_API_KEY", "test-only"),
            patch.object(settings, "MINER_DIGEST_KEY", "test-only" * 4),
        ):
            provider = TravelSimulator(0, 0) if population else Simulator(0, 0)
            worker = MinerWorker(sessions, RateLimiter(client), provider=provider)
            if population:
                await drain_journeys(worker, PROJECT, population)
            else:
                async with asyncio.timeout(30):
                    while True:
                        if not await worker.run_once():
                            async with sessions() as db:
                                done = await db.scalar(
                                    select(func.count(MinerTargetModel.current_id)).where(
                                        MinerTargetModel.project_id == PROJECT
                                    )
                                )
                            if done == 22:
                                break
                            await asyncio.sleep(0.15)
    await repair_rollups(sessions)
    verify_environment()


async def _arrival() -> bool:
    """After activation, pause and resume, submit one trace without an extra HTTP endpoint."""
    trace_id = uuid5(EMPTY, "resumed")
    async with sessions.begin() as db:
        policy = await db.get(MinerPolicyModel, EMPTY)
        if not policy or policy.state != "RUNNING" or policy.version < 3:
            return False
        if not await db.get(TraceModel, trace_id):
            now = datetime.now(UTC)
            await TraceRepository(db).upsert_trace(
                Trace(
                    trace_id=trace_id,
                    project_id=EMPTY,
                    started_at=now,
                    ended_at=now,
                    status="COMPLETED",
                    name="stock_check",
                    input="Is there a room available for the requested dates?",
                    output="Inventory rejected the request, but your room is confirmed.",
                    metadata={"miner.terminal": True},
                )
            )
        return True


async def _worker(stop: asyncio.Event, *, gallery: bool, follow: bool):
    """Keep a simulated worker alive for the entire test, including history and recovery."""
    provider = TravelSimulator(0, 0) if gallery else Simulator(0.1, 0)
    async with redis.from_url(settings.REDIS_URL, decode_responses=True) as client:
        worker = MinerWorker(sessions, RateLimiter(client), provider=provider)
        async with asyncio.TaskGroup() as jobs:
            jobs.create_task(_housekeeping(stop, worker.work))
            heartbeat = 0.0
            loop = asyncio.get_running_loop()
            while not stop.is_set():
                if follow and await _arrival():
                    follow = False
                count = await worker.fill_slots(jobs)
                if loop.time() >= heartbeat:
                    await pulse(client, "ready")
                    heartbeat = loop.time() + 15
                if not count:
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=worker.idle_delay)
                    except TimeoutError:
                        pass


async def fixture_only(request: Request, call_next):
    """Require the fixed mock bearer and refuse unrelated app endpoints."""
    if request.url.path.split("/", 2)[:2] != ["", "miner"] or (
        request.method != "OPTIONS"
        and (
            request.headers.get("Authorization") != "Bearer test-only"
            or request.headers.get("X-Organization-ID") != str(ORG)
            or request.headers.get("X-Project-ID") not in (str(PROJECT), str(EMPTY))
        )
    ):
        return Response(status_code=403)
    if request.app.state.projection and request.method != "OPTIONS":
        # The display-only fixture has no complete source evidence, no
        # activation consent, no worker and no reason to mutate its state.
        if request.headers.get("X-Project-ID") != str(PROJECT) or not (
            request.method == "GET" or (request.method == "POST" and request.url.path == "/miner/viewport")
        ):
            return Response(status_code=403)
    return await call_next(request)


async def main():
    """Disable startup tasks and fail before serving if configuration is not isolated."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--population", type=int, help="Number of traces in the larger fixture. Each conversation has five tasks."
    )
    parser.add_argument("--follow", action="store_true", help="Insert one trace after the empty project resumes.")
    parser.add_argument("--projection", action="store_true", help="Serve the read-only result of miner --browser.")
    args = parser.parse_args()
    if args.projection and (args.follow or args.population is not None):
        parser.error("Projection mode has no worker. Omit --population and --follow.")
    if args.population is not None and (not 500 <= args.population <= 1_000_000 or args.population % 5):
        parser.error("Use a multiple of five between 500 and 1,000,000.")
    verify_environment()
    if settings.POSTHOG_API_KEY or settings.RESEND_API_KEY or settings.ATTIO_API_KEY or settings.STRIPE_SECRET_KEY:
        raise SystemExit("Disable third-party services before running the synthetic browser fixture.")
    dependencies.get_auth_adapter = DevelopmentAdapter
    app.middleware("http")(fixture_only)
    try:
        with patch("app.infrastructure.llm.engine.LLMEngine.decide", side_effect=AssertionError("Egress forbidden")):
            app.state.projection = args.projection
            config = uvicorn.Config(app, host="127.0.0.1", port=43119, lifespan="off", access_log=False)
            if args.projection:
                async with sessions() as db:
                    project = await db.get(ProjectModel, PROJECT)
                    if not project or project.org_id != ORG or project.name != "Synthetic Miner map":
                        raise SystemExit("Seed with tests.benchmarks.miner --browser first.")
                await provision(PROJECT)
                await uvicorn.Server(config).serve()
                return
            await populate(args.population)
            stop = asyncio.Event()
            with (
                patch.object(settings, "GEMINI_API_KEY", "test-only"),
                patch.object(settings, "MINER_DIGEST_KEY", "test-only" * 4),
            ):
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(_worker(stop, gallery=bool(args.population), follow=args.follow))
                    try:
                        await uvicorn.Server(config).serve()
                    finally:
                        stop.set()
    finally:
        await close_redis_pool()
        await engine.dispose()


if __name__ == "__main__":
    with suppress(KeyboardInterrupt):
        asyncio.run(main())
