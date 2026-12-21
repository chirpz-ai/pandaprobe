"""Single-round-trip capture, on the same connection as the trace mutation."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import any_, cast, delete, func, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import ARRAY, UUID as PGUuid
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.db.models import (
    DecisionAttemptModel as Attempt,
    MinerFindingModel as Finding,
    MinerPolicyModel as Miner,
    MinerRollupModel as Rollup,
    MinerTargetModel as Target,
    TraceModel as Trace,
)
from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
from app.infrastructure.db.repositories.miner_grouping_repo import refresh_representatives
from app.infrastructure.db.repositories.miner_repo import complete_drain, invalidate
from app.registry.settings import settings

# Read the old membership before the upsert. Writes to a trace already hold its row lock.
# The queue key is the target itself. Workers compare generation AND lease, so a fresh
# mutation can never be overwritten by an older inference, even when the clock ties.
_CAPTURE_CHANGES = """
policy AS MATERIALIZED (
 SELECT project_id, policy, policy_version, since, state,
    (state='RUNNING' OR (state='LIMITED' AND reason IS DISTINCT FROM 'project_cap')) AS admitting
 FROM miner_policy
 WHERE project_id=:project AND activated_at IS NOT NULL
 FOR KEY SHARE OF miner_policy
), src AS MATERIALIZED (
 SELECT t.trace_id,t.started_at,t.environment,t.release,t.name,t.session_id,t.status,t.created_at,t.prior_session,
   coalesce((p.policy->>'trust_session_close')::boolean,false) AND
     t.metadata->'miner.session_closed'='true'::jsonb AND t.status IN ('COMPLETED','ERROR') AS closed,
   old.scan_id IS NOT NULL AS previous_scan,old.session_id AS old_session,old.source_at AS old_at,old.id AS old_id,
   t.created_at>=p.since AND p.admitting AS prospective,
   (p.policy->>'trace_enabled')::boolean AS trace_enabled,
   (p.policy->>'session_enabled')::boolean AS session_enabled,
   (cardinality(ARRAY(SELECT jsonb_array_elements_text(p.policy->'environments')))=0 OR
     (p.policy->'environments') ? coalesce(t.environment,'')) AND
   t.tags @> ARRAY(SELECT jsonb_array_elements_text(p.policy->'tags'))::varchar[] AND
   NOT t.tags && ARRAY(SELECT jsonb_array_elements_text(p.policy->'excluded_tags'))::varchar[] AND
   NOT t.tags && ARRAY['pandaprobe:private','pandaprobe:internal']::varchar[] AND
   (NOT (t.metadata ? 'miner.exclude') OR t.metadata->>'miner.exclude'='false') AND
   coalesce(t.metadata->>'pandaprobe.origin','') NOT IN ('evaluation','investigation','maintenance','internal') AND
   coalesce(t.metadata->'pandaprobe.reflect'->>'role','task')='task' AS included
 FROM policy p JOIN changed t ON t.project_id=p.project_id
 LEFT JOIN miner_targets old ON old.project_id=p.project_id AND old.trace_id=t.trace_id
 WHERE NOT EXISTS (SELECT 1 FROM miner_erasures e WHERE e.project_id=t.project_id
   AND e.source_hash=encode(sha256(uuid_send(t.project_id)||uuid_send(t.trace_id)),'hex')
   AND e.expires_at>now())
), trace_jobs AS (
 INSERT INTO miner_targets AS q (project_id,kind,trace_id,session_id,source_at,changed_at,generation,
   environment,release,workflow,policy_version,quality,eligible_mask,failed_mask,x,y,
   first_dirty,due_at,attempts,corrections,reopens,origin,intent,reason)
 SELECT p.project_id,'trace',s.trace_id,s.session_id,s.started_at,now(),1,
   s.environment,s.release,s.name,p.policy_version,
   CASE WHEN s.included AND s.trace_enabled AND p.admitting AND (s.prospective OR s.previous_scan) THEN 'waiting' ELSE 'unavailable' END,0,0,
   3000+abs(hashtext(s.trace_id::text)::bigint)%60000, 60500+abs(hashtext('y'||s.trace_id::text)::bigint)%4000,
   CASE WHEN s.status IN ('COMPLETED','ERROR') THEN now() END,
   CASE WHEN s.included AND s.trace_enabled AND p.admitting AND (s.prospective OR s.previous_scan) THEN
     CASE WHEN s.status IN ('COMPLETED','ERROR') THEN now()+make_interval(secs=>(p.policy->>'trace_quiet_seconds')::int)
       ELSE now()+interval '6 hours' END END,0,0,0,'live','initial',
   CASE WHEN NOT s.included OR NOT s.trace_enabled THEN 'excluded' WHEN NOT p.admitting OR NOT (s.prospective OR s.previous_scan) THEN 'admission closed'
     WHEN s.status NOT IN ('COMPLETED','ERROR') THEN 'unfinished task' END
 FROM src s CROSS JOIN policy p
 WHERE s.old_id IS NOT NULL OR (s.prospective AND s.included AND s.trace_enabled)
 ORDER BY s.trace_id
 ON CONFLICT (project_id,trace_id) DO UPDATE SET
   session_id=excluded.session_id,source_at=excluded.source_at,environment=excluded.environment,
   release=excluded.release,workflow=excluded.workflow,generation=q.generation+1,changed_at=now(),
   first_dirty=CASE WHEN excluded.first_dirty IS NULL THEN NULL ELSE coalesce(q.first_dirty,now()) END,
   due_at=CASE WHEN excluded.first_dirty IS NULL THEN excluded.due_at
     WHEN excluded.due_at IS NOT NULL THEN least(excluded.due_at,coalesce(q.first_dirty,now())+interval '5 minutes') END,
   policy_version=excluded.policy_version,quality=excluded.quality,reason=excluded.reason,
   current_id=NULL,local_evidence=NULL,eligible_mask=0,failed_mask=0,primary_issue=NULL,attempts=0,
   x=excluded.x,y=excluded.y
 RETURNING kind,source_at,id
), sessions AS (
 SELECT DISTINCT ON (sid) sid,s.* FROM src s
 CROSS JOIN LATERAL (SELECT s.session_id AS sid UNION SELECT s.old_session UNION SELECT s.prior_session
  UNION SELECT o.conversation_id FROM miner_targets o WHERE o.project_id=:project
   AND o.turn_ids IS NOT NULL AND o.turn_ids @> ARRAY[s.trace_id] AND o.conversation_id IS DISTINCT FROM s.session_id) v
 WHERE sid IS NOT NULL AND sid!=''
 ORDER BY sid,s.started_at DESC,s.trace_id DESC
), session_jobs AS (
 INSERT INTO miner_targets AS q (project_id,kind,conversation_id,session_id,source_at,changed_at,generation,
   environment,release,workflow,policy_version,quality,eligible_mask,failed_mask,x,y,
   first_dirty,due_at,attempts,corrections,reopens,origin,intent,reason)
 SELECT p.project_id,'session',s.sid,s.sid,s.started_at,now(),1,s.environment,s.release,s.name,p.policy_version,
   CASE WHEN p.admitting AND s.session_enabled THEN 'waiting' ELSE 'stale' END,0,0,
   3000+abs(hashtext(s.sid)::bigint)%60000,60500+abs(hashtext('y'||s.sid)::bigint)%4000,now(),
   CASE WHEN p.admitting AND s.session_enabled THEN now()+make_interval(secs=>CASE
     WHEN s.closed AND s.included AND s.sid=s.session_id AND NOT EXISTS (
       SELECT 1 FROM traces newer WHERE newer.project_id=p.project_id AND newer.session_id=s.sid
         AND (newer.started_at,newer.trace_id)>(s.started_at,s.trace_id) AND newer.trace_id!=s.trace_id
     ) THEN 1 ELSE (p.policy->>'session_quiet_seconds')::int END) END,
   0,0,0,'live','initial',NULL
 FROM sessions s CROSS JOIN policy p
 WHERE (s.prospective AND s.session_enabled AND s.included) OR EXISTS
    (SELECT 1 FROM miner_targets o WHERE o.project_id=p.project_id AND o.conversation_id=s.sid)
 ORDER BY s.sid
 ON CONFLICT(project_id,conversation_id) DO UPDATE SET
   generation=q.generation+1,changed_at=greatest(q.changed_at,excluded.changed_at),
   source_at=greatest(q.source_at,excluded.source_at),
   release=CASE WHEN excluded.source_at >= q.source_at THEN excluded.release ELSE q.release END,
   environment=CASE WHEN excluded.source_at >= q.source_at THEN excluded.environment ELSE q.environment END,
   -- An earlier turn can have taken its snapshot before the newer
   -- turn's commit. The locked conflict row sees both transactions.
   first_dirty=now(),due_at=CASE
     WHEN excluded.due_at IS NULL THEN NULL
     WHEN excluded.source_at<q.source_at THEN greatest(q.changed_at,excluded.changed_at)+
       make_interval(secs=>(SELECT (policy->>'session_quiet_seconds')::int FROM policy))
     ELSE excluded.due_at END,policy_version=excluded.policy_version,
   quality=excluded.quality,reason=NULL,current_id=NULL,local_evidence=NULL,eligible_mask=0,failed_mask=0,primary_issue=NULL,attempts=0,
   x=excluded.x,y=excluded.y
 RETURNING kind,source_at,id
), dirty AS (
 SELECT kind,source_at FROM trace_jobs UNION ALL SELECT kind,source_at FROM session_jobs
 UNION ALL SELECT 'trace',old_at FROM src WHERE old_at IS NOT NULL
 UNION ALL SELECT 'session',m.source_at FROM miner_targets m JOIN sessions s ON m.conversation_id=s.sid WHERE m.project_id=:project
), hours AS MATERIALIZED (
 SELECT DISTINCT kind,date_trunc('hour',source_at,'UTC') AS bucket FROM dirty
), already_dirty AS MATERIALIZED (
 -- Writers may share an invalidated hour. FOR SHARE prevents a concurrent
 -- repair from clearing it until this change is visible, without serializing
 -- every trace behind an exclusive ON CONFLICT row lock on the current hour.
 SELECT r.kind,r.bucket FROM miner_rollups r JOIN hours h USING(kind,bucket)
 WHERE r.project_id=:project AND r.dirty ORDER BY 1,2 FOR SHARE OF r
), buckets AS (
 INSERT INTO miner_rollups AS r (project_id,kind,bucket,counts,dirty)
 SELECT :project,h.kind,h.bucket,'{}'::jsonb,true FROM hours h
 LEFT JOIN already_dirty d USING(kind,bucket) WHERE d.bucket IS NULL ORDER BY 2,3
 ON CONFLICT(project_id,kind,bucket) DO UPDATE SET dirty=true WHERE NOT r.dirty
 RETURNING bucket
), watermark AS (
-- Data-changing CTEs have no implicit execution order. Aggregate the
-- RETURNING stream even when all buckets were already dirty so every
-- path takes target, bucket, then watermark locks in that order.
INSERT INTO miner_changes AS c (project_id,shard,version,changed_at)
 SELECT :project,mod(txid_current(),16),1,now() FROM buckets HAVING EXISTS (SELECT 1 FROM dirty)
 ON CONFLICT(project_id,shard) DO UPDATE SET version=c.version+1,changed_at=now()
)
SELECT trace_id FROM changed
"""


def with_capture(mutation: str):
    """Append the same atomic capture to a typed INSERT RETURNING or a post-update read.

    Only SQL constants belong here. All values, including the project, are bound parameters.
    The RETURNING projection is explicit so the CTE never materializes large trace bodies.
    """
    return text("WITH changed AS (" + mutation + "), " + _CAPTURE_CHANGES)


_CAPTURE = with_capture("""
    SELECT trace_id, project_id, started_at, environment, release, name, session_id, status,
           created_at, tags, metadata, CAST(:previous AS varchar) AS prior_session
    FROM traces WHERE project_id=:project AND trace_id=ANY(CAST(:ids AS uuid[]))
""")


async def capture(
    db: AsyncSession,
    project: UUID,
    ids: list[UUID],
    previous: str | None = None,
) -> None:
    """Never open a connection or make an external request from the ingestion transaction."""
    if not ids:
        return
    await db.execute(_CAPTURE, {"project": project, "ids": ids, "previous": previous})


async def erase(
    db: AsyncSession, project: UUID, *, traces: list[UUID] | None = None, session: str | None = None
) -> int:
    """Erase a scoped source set and all its derivatives in the deletion transaction.

    Fence publication *before* FK cascades. Existing active memberships have
    to be collected while the original target IDs still exist. A source that
    moved can also belong to a previous conversation's last settled manifest.
    """
    if (traces is None) == (session is None):
        raise ValueError("Provide either trace IDs or a conversation.")
    scope = [
        Trace.project_id == project,
        Trace.trace_id == any_(cast(traces, ARRAY(PGUuid))) if traces is not None else Trace.session_id == session,
    ]
    # Match ingestion lock order, including emergency capture interruption.
    # NO KEY UPDATE blocks edits but allows a history insert's FK check to
    # complete before we fence publication and enumerate all derived rows.
    selected = (
        await db.execute(
            select(Trace.trace_id, Trace.session_id)
            .where(*scope)
            .order_by(Trace.trace_id)
            .with_for_update(key_share=True)
        )
    ).all()
    if not selected:
        return 0
    ids = [key for key, _ in selected]
    sessions = {sid for _, sid in selected if sid}
    keys = any_(cast(ids, ARRAY(PGUuid)))
    miner = await db.get(Miner, project, with_for_update={"key_share": True}, populate_existing=True)
    if not miner:
        return (
            await db.execute(
                delete(Trace)
                .where(Trace.project_id == project, Trace.trace_id == keys)
                .execution_options(synchronize_session=False)
            )
        ).rowcount
    conversations = or_(Target.conversation_id.in_(sessions), Target.turn_ids.overlap(ids))
    affected = [Target.project_id == project, or_(Target.trace_id == keys, conversations)]
    await db.execute(
        select(Target.id)
        .where(*affected)
        .order_by(Target.kind.desc(), Target.trace_id, Target.conversation_id)
        .with_for_update()
    )
    attempts = await db.execute(
        select(Attempt.id, Attempt.scan_id)
        .join(Target, (Target.lease == Attempt.id) & (Target.project_id == Attempt.project_id))
        .where(*affected, Target.authorized_at.is_not(None), Target.lease.is_not(None))
    )
    ledger = DecisionLedger(db)
    for lease, scan_id in attempts:
        await ledger.release(project, scan_id, lease)
    affected_issues = set(
        await db.scalars(
            select(Finding.issue_id)
            .join(Target, (Target.id == Finding.target_id) & (Target.project_id == Finding.project_id))
            .where(*affected)
            .distinct()
        )
    )
    # Discard workflow/release metadata immediately, including dirty buckets.
    buckets = select(Target.kind, func.date_trunc("hour", Target.source_at, "UTC")).where(*affected)
    await db.execute(
        update(Rollup)
        .where(Rollup.project_id == project, tuple_(Rollup.kind, Rollup.bucket).in_(buckets))
        .values(dirty=True, counts={})
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        delete(Target)
        .where(Target.project_id == project, Target.kind == "session", conversations)
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        delete(Trace)
        .where(Trace.project_id == project, Trace.trace_id == keys)
        .execution_options(synchronize_session=False)
    )
    await complete_drain(db, miner)
    if affected_issues:
        await refresh_representatives(db, project, affected_issues)
    await db.execute(
        text("""
      INSERT INTO miner_erasures(project_id,source_hash,expires_at)
      SELECT :project,encode(sha256(uuid_send(:project)||uuid_send(t)),'hex'),now()+make_interval(secs=>:seconds)
      FROM unnest(CAST(:ids AS uuid[])) t
      ON CONFLICT (project_id,source_hash) DO UPDATE SET expires_at=excluded.expires_at
    """),
        {"project": project, "ids": ids, "seconds": max(600, settings.MINER_LEASE_SECONDS * 2)},
    )
    await invalidate(db, project, erasure=True)
    return len(ids)
