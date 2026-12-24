"""Read-only PostgreSQL sizing for the disposable Miner benchmark database.

Use a fresh stack for each workload. Physical sizes include table and index
free space, TOAST and retained history. WAL positions are cluster-wide.
"""

from __future__ import annotations

import asyncio
import json

from sqlalchemy import text

from app.core.miner.manifest import pack_manifest, unpack_manifest
from tests.benchmarks.miner import engine, sessions, verify_environment


async def counters() -> dict[str, int]:
    """Read lightweight cumulative counters. Only differences are meaningful."""
    verify_environment()
    async with sessions() as db:
        row = (
            (
                await db.execute(
                    text("""
            SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), '0/0') AS wal_bytes,
                   deadlocks, temp_bytes, blks_read, blks_hit, pg_database_size(datname) AS database_bytes,
                   (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()) AS connections,
                   (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock') AS waiting,
                   coalesce((SELECT sum(n_dead_tup) FROM pg_stat_user_tables
                             WHERE schemaname=current_schema() AND relname ~ '^(miner_|decision_)'),0) AS estimated_dead
              FROM pg_stat_database WHERE datname=current_database()
        """)
                )
            )
            .mappings()
            .one()
        )
        return {k: int(v) for k, v in row.items()}


async def _reference_sizes(db) -> list[dict]:
    """Compare equivalent uncompressed JSONB. Physical relation sizes also reflect TOAST and free space."""
    rows = (
        await db.execute(
            text("""
            SELECT t.kind, b.manifest FROM
                (SELECT project_id, target_id, manifest FROM miner_evidence LIMIT 512) b
            JOIN miner_targets t ON t.project_id=b.project_id AND t.id=b.target_id
        """)
        )
    ).all()
    examples = []
    for kind, stored in rows:
        raw = unpack_manifest(stored)
        if raw:
            compact = pack_manifest(raw)
            assert unpack_manifest(compact) == raw
            examples.append(dict(kind=kind, reference_objects=raw, compact=compact))
    sizes = await db.execute(
        text("""
        SELECT kind, count(*) AS samples,
               round(avg(pg_column_size(reference_objects)))::int AS objects_bytes,
               round(avg(pg_column_size(compact)))::int AS compact_bytes
          FROM jsonb_to_recordset(CAST(:pairs AS jsonb))
            AS samples(kind text, reference_objects jsonb, compact jsonb)
         GROUP BY kind ORDER BY kind
    """),
        dict(pairs=json.dumps(examples)),
    )
    return [dict(r) for r in sizes.mappings()]


async def sizes() -> dict:
    """Measure all decision and Miner relations, even those with no live rows."""
    verify_environment()
    async with sessions() as db:
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        rows = (
            (
                await db.execute(
                    text("""
            SELECT relname, pg_table_size(relid) AS heap, pg_indexes_size(relid) AS indexes,
                   pg_total_relation_size(relid) AS total,
                   n_live_tup AS estimated_live, n_dead_tup AS estimated_dead,
                   autovacuum_count AS vacuums, seq_scan AS sequential, idx_scan AS indexed,
                   n_tup_upd AS updates, n_tup_hot_upd AS heap_only_updates
              FROM pg_stat_user_tables
             WHERE schemaname=current_schema() AND relname ~ '^(miner_|decision_)'
             ORDER BY pg_total_relation_size(relid) DESC, relname
        """)
                )
            )
            .mappings()
            .all()
        )
        population = (
            (
                await db.execute(
                    text("""
            SELECT count(*) AS targets, count(*) FILTER(WHERE kind='trace') AS traces,
                   count(*) FILTER(WHERE kind='session') AS sessions, count(current_id) AS current,
                   count(due_at) AS queued, count(lease) AS leased,
                   (SELECT count(*) FROM miner_assessments) AS assessments,
                   (SELECT count(*) FROM miner_evidence) AS bindings,
                   (SELECT count(*) FROM miner_findings) AS findings,
                   (SELECT count(*) FROM decision_eval_usage WHERE status='settled') AS settled,
                   (SELECT count(*) FROM decision_eval_attempts) AS attempts
            FROM miner_targets
        """)
                )
            )
            .mappings()
            .one()
        )
        physical = {key: sum(r[key] for r in rows) for key in ("heap", "indexes", "total")}
        return {
            "population": dict(population),
            "manifest_sample": await _reference_sizes(db),
            "allocated_bytes": physical,
            "bytes_per_target": {k: round(v / population["targets"], 2) for k, v in physical.items()}
            if population["targets"]
            else None,
            "relations": {r["relname"]: {k: v for k, v in r.items() if k != "relname"} for r in rows},
        }


async def main() -> None:
    """Report synthetic aggregate statistics without source values or IDs."""
    try:
        print(json.dumps({"database": await counters(), **await sizes()}, indent=2))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
