"""Management-plane API for one project's continuous Miner."""

from collections.abc import AsyncIterator
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.context import ApiContext
from app.api.dependencies import get_miner_context, require_miner_admin, require_miner_writer
from app.api.rate_limit import limiter
from app.api.v1 import miner_schemas as out
from app.core.evals.metrics.system_one.metric import AUTOMATIC_METRICS, GUIDANCE, RECIPES, TRAJECTORY_METRICS
from app.core.miner.entities import Estimate, HistoryRequest
from app.core.miner.investigation import InvestigationContext, Reference
from app.core.miner.policy import POLICY_VERSION, PRICE_VERSION, Mutation
from app.core.miner.views import AuditLane, InboxLane, Review, Selection, View, Viewport
from app.infrastructure.db.engine import get_db_session
from app.infrastructure.db.repositories.miner_dispatch_repo import current_control
from app.infrastructure.db.repositories.miner_issues_repo import IssueRepository
from app.infrastructure.db.repositories.miner_repo import verify_access
from app.infrastructure.db.repositories.miner_views_repo import MinerViews
from app.infrastructure.redis.client import get_redis
from app.infrastructure.redis.miner_health import dispatch_status
from app.registry.constants import MembershipRole
from app.registry.exceptions import ConflictError
from app.registry.settings import settings
from app.services.miner_evidence_service import EvidenceService
from app.services.miner_service import MinerService
from app.services.miner_usage_service import MinerUsage
from app.services.miner_viewport_service import read_viewport

VARY = "Authorization, X-Organization-ID, X-Project-ID"


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = VARY


router = APIRouter(prefix="/miner", tags=["Miner"], dependencies=[Depends(_private)])
Project = Annotated[ApiContext, Depends(get_miner_context)]
Admin = Annotated[ApiContext, Depends(require_miner_admin)]
Reviewer = Annotated[ApiContext, Depends(require_miner_writer)]
# Release locks and propagate commit failures before sending successful responses.
Database = Annotated[AsyncSession, Depends(get_db_session, scope="function")]
Cache = Annotated[Redis, Depends(get_redis)]
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$")]
Limit = Annotated[int, Query(ge=1, le=200)]
After = Annotated[str | None, Query(max_length=1024)]
NodeId = Annotated[int, Path(gt=0, lt=2**63)]


async def _consistent(db: Database) -> bool:
    """Acquire an MVCC snapshot before the first management-plane database read."""
    if db.in_transaction():
        # An outer transaction (e.g. an embedding test client) owns its isolation.
        # Keep strict commit-clock verification in this case.
        return False
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    return True


async def _live(
    consistent: Annotated[bool, Depends(_consistent)],
    ctx: Project,
    db: Database,
    redis: Cache,
    view: Annotated[View, Depends()],
    snapshot: Annotated[str | None, Query(min_length=32, max_length=32)] = None,
) -> AsyncIterator[MinerViews]:
    reader = await MinerViews(db, ctx.project.id, view, redis).open(snapshot)
    erasure = await reader.erasure_clock()
    yield reader
    if not consistent:
        await verify_access(db, ctx.project.id, ctx.organization.id, ctx.user.id, version=reader.version)
        reader.report_tiles(consistent=True)
        return
    # End the snapshot and revalidate against committed state. Routine new
    # observations do not invalidate a coherent as-of answer. Loss of access
    # and source deletion do, even when they overlap a slow aggregate query.
    await db.commit()
    await reader.verify_observations()
    await verify_access(
        db,
        ctx.project.id,
        ctx.organization.id,
        ctx.user.id,
        version=reader.version if snapshot or reader.require_current else None,
        erasure=erasure,
    )
    reader.report_tiles(consistent=True)


LiveReader = Annotated[MinerViews, Depends(_live, scope="function")]


async def _strict(reader: LiveReader) -> MinerViews:
    """Build even a cache miss in one snapshot and require that clock at delivery."""
    reader.require_current = True
    return reader


Reader = Annotated[MinerViews, Depends(_strict, scope="function")]


@router.get("", response_model=out.MinerStatus)
async def status(ctx: Project, db: Database, redis: Cache) -> dict:
    """Get lifecycle, admission, permission and accepted project settings."""
    current = await MinerService(db, ctx.project.id).status()
    dispatch = "egress_disabled" if (await current_control(db)).suspended else await dispatch_status(redis)
    role = await verify_access(db, ctx.project.id, ctx.organization.id, ctx.user.id)
    return {
        **current,
        "can_manage": role in {MembershipRole.OWNER, MembershipRole.ADMIN},
        "dispatch": dispatch,
        "organization_throughput": settings.miner_throughput(ctx.organization.id),
        "required_consent": {"policy_version": POLICY_VERSION, "price_version": PRICE_VERSION},
    }


@router.patch("", response_model=out.Lifecycle)
async def configure(ctx: Admin, db: Database, key: Key, body: Mutation) -> dict:
    """Replace the policy conditionally, with renewed consent for egress and pricing."""
    return await MinerService(db, ctx.project.id).mutate("configure", body, key, ctx.user.id)


@router.post("/start", response_model=out.Lifecycle)
async def start(ctx: Admin, db: Database, key: Key, body: Mutation) -> dict:
    """Activate once or restart prospectively after a stop."""
    return await MinerService(db, ctx.project.id).mutate("start", body, key, ctx.user.id)


@router.post("/pause", response_model=out.Lifecycle)
async def pause(ctx: Admin, db: Database, key: Key, body: Mutation) -> dict:
    """Close admission and let already authorized requests drain."""
    return await MinerService(db, ctx.project.id).mutate("pause", body, key, ctx.user.id)


@router.post("/resume", response_model=out.Lifecycle)
async def resume(ctx: Admin, db: Database, key: Key, body: Mutation) -> dict:
    """Resume prospectively. Use a separate, capped history command to cover a gap."""
    return await MinerService(db, ctx.project.id).mutate("resume", body, key, ctx.user.id)


@router.post("/stop", response_model=out.Lifecycle)
async def stop(ctx: Admin, db: Database, key: Key, body: Mutation) -> dict:
    """Stop dispatch without deleting historical assessments."""
    return await MinerService(db, ctx.project.id).mutate("stop", body, key, ctx.user.id)


@router.get("/metrics", response_model=out.Catalog)
async def metrics(ctx: Project) -> dict:
    """Return supported checks and exact input requirements by scope."""
    return {
        "items": [
            {
                **r.model_dump(exclude={"questions"}),
                "automatic": r.metric_name in AUTOMATIC_METRICS,
                "guidance": GUIDANCE[r.metric_name],
                "questions": [{"type": q.type, "summary": q.instructions, "weight": q.weight} for q in r.questions],
                "unavailable_if": ["missing " + key for key in r.requires]
                + ["incomplete evidence", "input budget exceeded"]
                + (["execution steps withheld"] if r.metric_name in TRAJECTORY_METRICS else [])
                + (["reply redacted"] if r.metric_name == "pii_leakage" else []),
            }
            for r in RECIPES.values()
        ]
    }


@router.post("/estimate", response_model=out.Forecast)
@limiter.limit("30/minute")
async def estimate(request: Request, reader: LiveReader, body: Estimate) -> dict:
    """Estimate incremental pooled events locally, without scheduling any work."""
    return await MinerUsage(reader.db, reader.redis, reader.project).estimate(body)


@router.get("/usage", response_model=out.Usage)
async def usage(reader: LiveReader, origin: Literal["live", "backfill", "catch_up"] | None = None) -> dict:
    """Show settled Miner events, pending reservations, cap and forecast."""
    return await MinerUsage(reader.db, reader.redis, reader.project).actual(origin)


@router.get("/overview", response_model=out.Overview)
async def overview(reader: LiveReader) -> dict:
    """Return exact source-time coverage and a snapshot for subsequent reads."""
    return await reader.overview()


@router.post("/viewport", response_model=out.ViewportFrame, response_model_exclude_unset=True)
@limiter.limit("60/minute")
async def viewport(request: Request, reader: LiveReader, body: Viewport) -> dict:
    """Refresh a busy project's visible tiles and summaries in one read-only snapshot."""
    return await read_viewport(reader, body)


@router.get("/changes", response_model=out.Invalidation)
async def changes(reader: LiveReader, after: Annotated[int, Query(ge=0)]) -> dict:
    """Coalesce invalidations since the client's last projection watermark."""
    if after > reader.version:
        raise ConflictError("Expired change cursor. Refresh the overview.")
    return {
        "snapshot": reader.snapshot,
        "watermark": reader.version,
        "invalidate": ["overview", "map", "session-links", "issues", "usage", "nodes"]
        if reader.version != after
        else [],
    }


@router.get(
    "/map/{z}/{x}/{y}",
    response_class=Response,
    responses={
        200: {"content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}},
        304: {"description": "Current private tile"},
    },
)
async def tile(
    reader: Reader,
    z: Annotated[int, Path(ge=0, le=12)],
    x: Annotated[int, Path(ge=0, le=4095)],
    y: Annotated[int, Path(ge=0, le=4095)],
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    """Get a little-endian point or density tile with a versioned dictionary."""
    etag = f'"{reader.snapshot}-{z}-{x}-{y}"'
    headers = {"Cache-Control": "private, no-cache, must-revalidate", "ETag": etag, "Vary": VARY}
    if if_none_match == etag:
        return Response(status_code=304, headers=headers)
    return Response(await reader.tile(z, x, y), media_type="application/octet-stream", headers=headers)


@router.get("/audit", response_model=out.AuditSample)
@limiter.limit("15/minute")
async def audit_sample(
    request: Request,
    reader: LiveReader,
    lane: AuditLane,
    seed: Annotated[int, Query(ge=0, le=2**31 - 1)],
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> dict:
    """Draw a bounded review sample from existing project results at no scan charge."""
    return await reader.audit(lane, seed, limit)


@router.get("/nodes", response_model=out.Page[out.Node])
async def nodes(reader: Reader, limit: Limit = 50, after: After = None) -> dict:
    """Get an accessible paged representation of the same map population."""
    return await reader.nodes(limit, after)


@router.get("/nodes/{id}", response_model=out.NodeDetail, response_model_exclude_unset=True)
async def node(reader: LiveReader, id: NodeId) -> dict:
    """Resolve an authorized visible target, distributions and localized evidence."""
    return await EvidenceService(reader).node(id)


@router.get("/nodes/{id}/evidence/{handle}")
async def evidence(
    reader: LiveReader,
    id: NodeId,
    handle: Annotated[str, Path(pattern=r"^E[1-9][0-9]{0,3}$")],
    generation: Annotated[int, Query(gt=0)],
    observation: Annotated[int, Query(gt=0)],
) -> Reference:
    """Resolve a generation-bound evidence handle to live source coordinates."""
    return await EvidenceService(reader).resolve(id, handle, generation, observation)


@router.get("/session-links", response_model=out.SessionLinks)
async def links(
    reader: Reader,
    limit: Annotated[int, Query(gt=0, le=10000)] = 5000,
    after: After = None,
    focus: Annotated[int | None, Query(gt=0, lt=2**63)] = None,
    x0: int = 0,
    y0: int = 0,
    x1: int = 65536,
    y1: int = 65536,
) -> dict:
    """Connect only truly consecutive turns with both endpoints in the requested view."""
    return await reader.links(limit=limit, after=after, focus=focus, bounds=(x0, y0, x1, y1))


@router.post("/selections", response_model=out.Area)
@limiter.limit("60/minute")
async def selection(request: Request, reader: LiveReader, key: Key, body: Selection) -> dict:
    """Count exact lasso membership and create a short-lived project-scoped handle."""
    return await reader.select_area(body, key)


@router.get("/clusters", response_model=out.Page[out.Issue])
@router.get("/issues", response_model=out.Page[out.Issue])
async def issues(reader: Reader, limit: Limit = 50, after: After = None, lane: InboxLane = "active") -> dict:
    """Get ranked, versioned visual groups with stable issue IDs, anchors and counts."""
    return await IssueRepository(reader).ranked(limit, after, lane=lane)


@router.get("/clusters/{id}", response_model=out.IssueDetail)
@router.get("/issues/{id}", response_model=out.IssueDetail)
async def detail(reader: Reader, id: UUID) -> dict:
    """Get comparable release populations, representatives, controls and review history."""
    return await IssueRepository(reader).detail(id)


@router.get("/issues/{id}/members", response_model=out.Page[out.Node])
async def members(reader: Reader, id: UUID, limit: Limit = 50, after: After = None) -> dict:
    """Get current, scoped issue members without double-counting overlapping issues."""
    return await reader.nodes(limit, after, id)


@router.post("/issues/{id}/reviews", response_model=out.ReviewReceipt)
async def review(ctx: Reviewer, db: Database, key: Key, id: UUID, body: Review) -> dict:
    """Record a versioned review. Preserve observations and the original audit trail."""
    return await IssueRepository(MinerViews(db, ctx.project.id, View())).review(id, body, key, ctx.user.id)


@router.get("/issues/{id}/context")
@limiter.limit("30/minute")
async def context(
    request: Request, reader: LiveReader, id: UUID, revision: Annotated[int, Query(gt=0)]
) -> InvestigationContext:
    """Build a short-lived, read-only investigation context for an exact issue revision."""
    return await EvidenceService(reader).context(id, revision)


@router.get("/backfills", response_model=list[out.HistoryJob])
async def jobs(ctx: Project, db: Database) -> list[dict]:
    """List running and recent history authorizations in the current project."""
    result = await MinerService(db, ctx.project.id).jobs()
    await verify_access(db, ctx.project.id, ctx.organization.id, ctx.user.id)
    return result


@router.post("/backfills", status_code=202, response_model=out.HistoryJob)
async def history(ctx: Admin, db: Database, key: Key, body: HistoryRequest) -> dict:
    """Authorize a separate capped catch-up or historical scan."""
    return await MinerService(db, ctx.project.id).backfill(body, key, ctx.user.id)


@router.get("/backfills/{id}", response_model=out.HistoryJob)
async def progress(ctx: Project, db: Database, id: UUID) -> dict:
    """Return progress for an authorized operation."""
    result = await MinerService(db, ctx.project.id).history(id)
    await verify_access(db, ctx.project.id, ctx.organization.id, ctx.user.id)
    return result


@router.post("/backfills/{id}/cancel", response_model=out.HistoryJob)
async def cancel(ctx: Admin, db: Database, key: Key, id: UUID) -> dict:
    """Cancel pending history work, preserving in-flight authorizations."""
    return await MinerService(db, ctx.project.id).cancel(id, key, ctx.user.id)
