"""Bounded operator queries and sparse issue events. No source text or unverified fields."""

from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
from uuid import UUID

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.miner.health import detection
from app.infrastructure.db.repositories.miner_rollups_repo import FORMAT
from app.logging import logger


def project_ref(project: UUID) -> str:
    """Stable identifier for comparing health logs without duplicating a project key."""
    return sha256(project.bytes).hexdigest()[:16]


def issue_event(db: AsyncSession, project: UUID, *, action: str, reversal: bool = False) -> None:
    """Report a new state transition only if the transaction commits."""
    session = db.sync_session
    transaction = session.get_transaction()

    @event.listens_for(session, "after_commit", once=True)
    def emit(committed):
        if committed.get_transaction() is transaction and not committed.in_nested_transaction():
            logger.info(
                "miner_issue_transition", project_ref=project_ref(project), action=action, feedback_reversal=reversal
            )


async def database_health(db: AsyncSession) -> dict:
    """Read aggregate PostgreSQL indicators for this database, never other users' queries."""
    result = await db.execute(
        text("""
        SELECT s.numbackends AS connections, s.deadlocks, s.temp_bytes, s.blks_read, s.blks_hit, s.stats_reset,
          (SELECT count(*) FROM pg_stat_activity a
            WHERE a.datid=s.datid AND a.wait_event_type='Lock') AS visible_lock_waits,
          (SELECT count(*) FROM miner_rollups WHERE dirty AND bucket < now()-interval '2 hours') AS older_dirty_hours
        FROM pg_stat_database s WHERE s.datname=current_database()
        """)
    )
    values = dict(result.mappings().one())
    if values["stats_reset"]:
        values["stats_reset"] = values["stats_reset"].isoformat()
    return values


# Walk a page of active policies per invocation. Read only compact fields for
# seven complete source hours beyond the per-kind settlement window and grace.
# The left join also advances the cursor across quiet or empty projects.
_WINDOWS = text("""
    WITH page AS MATERIALIZED (
      SELECT p.project_id, p.policy
      FROM miner_policy p
      WHERE p.state IN ('RUNNING','LIMITED','ERROR','DRAINING')
        AND p.project_id > CAST(:after AS uuid)
      ORDER BY p.project_id LIMIT :page_size
    ), windows AS (
      SELECT p.project_id, k.kind,
        date_trunc('hour',now()-make_interval(secs => 180 +
          coalesce((p.policy ->> (k.kind || '_quiet_seconds'))::int,k.quiet)), 'UTC') AS cutoff
      FROM page p CROSS JOIN (VALUES ('trace',60), ('session',1800)) AS k(kind,quiet)
    )
    SELECT w.project_id, w.kind, w.cutoff, r.bucket, r.bucket = w.cutoff - interval '1 hour' AS recent,
      (NOT r.dirty AND r.format_version=:format) AS ready,
      r.counts->'versions' AS versions, r.counts->'policies' AS policies,
      r.counts->'stats' AS stats, r.counts->'loss' AS loss
    FROM windows w LEFT JOIN miner_rollups r
      ON r.project_id=w.project_id AND r.kind=w.kind
      AND r.bucket>=w.cutoff - interval '7 hours' AND r.bucket<w.cutoff
    ORDER BY w.project_id,w.kind,r.bucket
""")


async def detection_page(
    db: AsyncSession, after: UUID | None = None, *, page_size: int = 32
) -> tuple[UUID | None, list[dict]]:
    """Compare like source windows within each project, rotating across the fleet."""
    rows = await db.execute(_WINDOWS, {"after": after or UUID(int=0), "format": FORMAT, "page_size": page_size})
    projects: dict[UUID, None] = {}
    groups = defaultdict(list)
    for row in rows.mappings():
        projects[row["project_id"]] = None
        if row["bucket"] is not None:
            groups[row["project_id"], row["kind"], row["cutoff"]].append(row)
    page = [
        dict(project_ref=project_ref(project), kind=kind, end_exclusive=cutoff.isoformat(), **detection(hours))
        for (project, kind, cutoff), hours in groups.items()
    ]
    last = next(reversed(projects)) if len(projects) == page_size else None
    return last, page
