"""ASGI measurements for the test-only projection fixture, including auth and serialization."""

import argparse
import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from hashlib import md5
from uuid import UUID

from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select

from app.api import dependencies
from app.infrastructure.auth.development import DevelopmentAdapter
from app.infrastructure.db.models import OrganizationModel, ProjectModel, SubscriptionModel
from app.infrastructure.db.repositories.billing_repo import BillingRepository
from app.infrastructure.db.repositories.identity_repo import IdentityRepository
from app.infrastructure.db.repositories.miner_repo import invalidate
from app.infrastructure.db.repositories.user_repo import UserRepository
from app.infrastructure.redis.client import close_redis_pool
from app.main import app
from app.registry.constants import MembershipRole, SubscriptionPlan
from tests.benchmarks.miner import engine, sessions, summary, verify_environment


async def provision(project):
    """Create only simulated memberships and a local paid-plan record, never call Stripe."""
    verify_environment()
    async with sessions.begin() as db:
        org = await db.scalar(
            select(ProjectModel.org_id)
            .join(OrganizationModel)
            .where(ProjectModel.id == project, OrganizationModel.name == "Synthetic load only")
        )
        if not org:
            raise ValueError("Use the project printed by the synthetic fixture")
        claims = DevelopmentAdapter().verify_token("test-only")
        user, _, _ = await UserRepository(db).upsert_user(claims.sub, claims.email)
        identity = IdentityRepository(db)
        if not await identity.get_membership(user.id, org):
            await identity.create_membership(user_id=user.id, org_id=org, role=MembershipRole.OWNER)
        if not await db.scalar(select(SubscriptionModel.id).where(SubscriptionModel.org_id == org)):
            billing = BillingRepository(db)
            sub = await billing.create_subscription(
                org, SubscriptionPlan.STARTUP, stripe_subscription_id="synthetic_" + str(org)
            )
            await billing.create_usage_record(org, sub.current_period_start, sub.current_period_end)
    return {"X-Organization-ID": str(org), "X-Project-ID": str(project), "Authorization": "Bearer test-only"}


async def run(args):
    """Measure concurrent short requests and the coherent multi-resource fallback."""
    headers = await provision(args.project)
    dependencies.get_auth_adapter = DevelopmentAdapter
    if args.profile:

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def started(conn, cursor, statement, parameters, context, executemany):
            context.benchmark_start = time.perf_counter()

        @event.listens_for(engine.sync_engine, "after_cursor_execute")
        def completed(conn, cursor, statement, parameters, context, executemany):
            elapsed = (time.perf_counter() - context.benchmark_start) * 1000
            if elapsed >= 10:
                # No bound parameters or results in performance reports.
                print(
                    json.dumps({"sql_ms": round(elapsed, 2), "shape": " ".join(statement.split())[:206]}), flush=True
                )

    start = (datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(days=7)).isoformat()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as client:

        async def request(path):
            before = time.perf_counter()
            url = "/miner" + ("/" + path if path != "status" else "")
            if path == "detail":
                sample = UUID(bytes=md5(b"synthetic-0", usedforsecurity=False).digest())
                url = "/miner/issues/" + str(sample)
            if path in ("filtered", "filtered-issues"):
                url = "/miner/overview" if path == "filtered" else "/miner/issues"
            if path == "viewport":
                response = await client.post(url, params={"start": start}, json={"tiles": ["0/0/0"]})
            else:
                params = (
                    {"start": start, "release": "canary"}
                    if path in ("filtered", "filtered-issues")
                    else {"start": start}
                )
                if path == "audit":
                    params.update({"lane": "passed", "seed": 1129})
                response = await client.get(url, params=params)
            elapsed = (time.perf_counter() - before) * 1000
            assert response.status_code == 200, (response.status_code, response.text[:300])
            if path == "viewport":
                body = response.json()
                assert body["overview"]["snapshot"] == body["issues"]["snapshot"]
            return elapsed, len(response.content)

        for path in args.endpoints:
            first, size = await request(path)
            times = []
            for _ in range(args.repeat):
                if args.churn:
                    # An ordinary arrival invalidates the full snapshot and
                    # marks only its own source hour dirty. Advance once per
                    # cohort of simultaneous viewers without changing totals.
                    async with sessions.begin() as db:
                        await invalidate(db, args.project, kind="trace", source_at=datetime.now(UTC))
                results = await asyncio.gather(*(request(path) for _ in range(args.viewers)))
                times.extend(t for t, _ in results)
            print(
                json.dumps(
                    dict(endpoint=path, churn=args.churn, first_ms=round(first, 2), size=size, **summary(times))
                ),
                flush=True,
            )


async def main():
    """Run on the isolated synthetic tables after the projection benchmark."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", type=UUID, required=True)
    parser.add_argument("--viewers", type=int, default=3)
    parser.add_argument("--repeat", type=int, default=7)
    parser.add_argument(
        "--endpoints",
        nargs="+",
        default=["overview", "map/0/0/0", "issues", "viewport"],
        choices=[
            "overview",
            "map/0/0/0",
            "issues",
            "viewport",
            "usage",
            "status",
            "detail",
            "filtered",
            "filtered-issues",
            "session-links",
            "nodes",
            "audit",
        ],
    )
    parser.add_argument("--profile", action="store_true")
    parser.add_argument("--churn", action="store_true", help="Advance the project clock before every viewer cohort.")
    args = parser.parse_args()
    if not 1 <= args.viewers * args.repeat <= 50 or min(args.repeat, args.viewers) < 1:
        parser.error("Use 1 to 50 requests per endpoint")
    try:
        await run(args)
    finally:
        await close_redis_pool()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
