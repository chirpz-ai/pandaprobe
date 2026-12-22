"""Compare exact signatures to bounded structural matching on synthetic failures.

Offline by default. --database also measures real grouping statements in a
rolled-back transaction on the isolated 5433 test service. No model or billing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import time
from collections import Counter, OrderedDict, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import islice
from uuid import UUID, uuid4

from app.core.evals.decisions.schema import MetricVerdict
from app.core.evals.metrics.system_one.schema import Projection
from app.core.miner.evidence import Evidence
from app.core.miner.grouping import Signature, nearest, observations

# Two different underlying inventory bugs deliberately have no distinguishing
# observable feature. This is a stress case for the limits of structural data.
_DEFECTS = [
    ("arrival-date", "reserve_hotel", "invalid_argument", "check_in"),
    ("departure-date", "reserve_hotel", "invalid_argument", "check_out"),
    ("missing-date", "reserve_hotel", "invalid_argument", ""),
    ("stale-stock", "reserve_hotel", "inventory_rejected", ""),
    ("stale-stock", "reserve_hotel", "inventory_rejected", ""),
    ("stale-stock", "reserve_hotel", "inventory_rejected", ""),
    ("stale-stock", "reserve_hotel", "inventory_rejected", ""),
    ("race", "reserve_hotel", "inventory_rejected", ""),
    ("rate", "reserve_hotel", "rate_limited", ""),
    ("unverified", "reserve_hotel", "", ""),
    ("authorization", "authorize_card", "access_denied", ""),
    ("decline", "authorize_card", "declined", ""),
    ("retry-timeout", "authorize_card", "timeout", ""),
]
_PATH = ("search", "filter", "availability", "select", "quote", "verify", "confirm")


@dataclass(slots=True)
class Example:
    """One failure with an independent repair label used only for measurement."""

    fix: str
    evidence: Evidence
    verdicts: dict[str, MetricVerdict]
    signature: Signature


def examples(count: int, seed: int) -> list[Example]:
    """Introduce workflow variation, harmless retries and missing local evidence."""
    rng = random.Random(seed)
    result = []
    for _ in range(count):
        fix, operation, error, field = rng.choice(_DEFECTS)
        path = list(_PATH)
        # No variant changes the underlying repair label.
        change = rng.randrange(8)
        if change == 1:
            path.insert(0, "authenticate")
        elif change == 2:
            path.insert(rng.randrange(1, len(path)), "audit")
        elif change == 3:
            path = path[1:]
        elif change == 4:
            path.insert(2, path[1])
        elif change == 5:
            path[0], path[1] = path[1], path[0]
        elif change == 6:
            path = path[-2:]
        path.append(operation)
        diag = [{"operation": operation, "category": error, "parameter": field, "handle": "E2"}] if error else []
        ev = Evidence(
            Projection(None, "", {}, 0, None),
            [{"handle": "E1", "field": "input"}, {"handle": "E2", "operation": operation, "field": "output"}],
            diag,
            path,
            [],
        )
        score = rng.random() * 0.4
        verdicts = {
            "task_completion": MetricVerdict(
                score=score,
                threshold=0.5,
                passed=False,
                compatibility_confidence=0.8,
                contributions=(score,),
            )
        }
        [(sig, _, _)] = observations(ev, verdicts, "booking", "prod")
        result.append(Example(fix, ev, verdicts, sig))
    return result


def agreement(actual: list[str], assignments: list[UUID]) -> dict:
    """Count pairs via the contingency table. No pair matrix or sampled denominator."""

    def pairs(groups):
        return sum(n * (n - 1) // 2 for n in Counter(groups).values())

    expected, clustered = pairs(actual), pairs(assignments)
    shared = pairs(zip(actual, assignments, strict=True))
    return {
        "groups": len(set(assignments)),
        "same_fix_pairs": expected,
        "grouped_pairs": clustered,
        "correct_pairs": shared,
        "false_merges": clustered - shared,
        "false_splits": expected - shared,
        "pair_precision": shared / clustered if clustered else None,
        "pair_recall": shared / expected if expected else None,
    }


def summary(values):
    """Report nearest-rank p95 including cold-start items."""
    return {
        "n": len(values),
        "mean": round(sum(values) / len(values), 3),
        "p95": round(sorted(values)[math.ceil(0.95 * len(values)) - 1], 3),
        "max": round(max(values), 3),
    }


def evaluate(cases: list[Example], assigned: list[UUID]) -> dict:
    """Keep invisible root causes distinct, even when the observed symptom is identical."""
    seen = defaultdict(set)
    for case, issue in zip(cases, assigned, strict=True):
        seen[case.signature.exact].add(issue)
    actual = [case.fix for case in cases]
    symptoms = ["stale-stock" if fix == "race" else fix for fix in actual]
    return {
        **agreement(actual, assigned),
        "signature_changes": sum(len(issues) > 1 for issues in seen.values()),
        "across_symptom_merges": agreement(symptoms, assigned)["false_merges"],
    }


def replay(cases: list[Example], *, structural: bool, remember: bool = True) -> dict:
    """Time the CPU path on one high-traffic partition, including misses and ambiguous pairs."""
    roots = {}
    by_partition = defaultdict(OrderedDict)
    assigned, times, compared = [], [], []
    for case in cases:
        start = time.thread_time_ns()
        sig = case.signature
        key = sig.exact
        issue = roots.get(key)
        pool = by_partition[sig.partition]
        candidates = []
        if not issue and structural and sig.can_match:
            candidates = list(
                islice(
                    (
                        (k, other)
                        for k, other in reversed(pool.items())
                        if other.operation == sig.operation
                        and sig.success_claim == other.success_claim
                        and (sig.error, sig.parameter) == (other.error, other.parameter)
                    ),
                    32,
                )
            )
            match = nearest(sig, candidates)
            if match:
                issue = match[0]
                if remember:
                    roots[key] = issue
        if not issue:
            issue = UUID(int=len(roots) + 1)
            roots[key] = issue
            pool[issue] = sig
        pool.move_to_end(issue)
        times.append((time.thread_time_ns() - start) / 1000)
        assigned.append(issue)
        compared.append(len(candidates))
    return {**evaluate(cases, assigned), "cpu_us": summary(times), "comparisons": summary(compared)}


async def database(cases: list[Example]) -> dict:
    """Measure actual assignment including evidence, issue and node writes before commit."""
    from sqlalchemy import event

    from app.infrastructure.db.models import (
        MinerAssessmentModel as Assessment,
        MinerSpecModel as Spec,
        MinerTargetModel as Target,
        TraceModel as Trace,
    )
    from app.infrastructure.db.repositories.miner_grouping_repo import group
    from tests.benchmarks.miner import engine, new_project, sessions, verify_environment

    verify_environment()
    project = await new_project("Synthetic grouping")
    started = datetime.now(UTC) - timedelta(days=1)
    ids = [uuid4() for _ in cases]
    assignments, measured, reads, statements = [], [], [], []
    try:
        async with sessions() as db:
            db.add(Spec(project_id=project, revision="synthetic", spec={}))
            targets = []
            for n, key in enumerate(ids):
                at = started + timedelta(seconds=n)
                db.add(Trace(trace_id=key, project_id=project, name="booking", status="COMPLETED", started_at=at))
                targets.append(
                    Target(
                        trace_id=key,
                        project_id=project,
                        kind="trace",
                        source_at=at,
                        workflow="booking",
                        environment="prod",
                        policy_version=1,
                    )
                )
            await db.flush()
            db.add_all(targets)
            await db.flush()
            assessments = [
                Assessment(
                    project_id=project,
                    target_id=t.id,
                    generation=1,
                    spec="synthetic",
                    digest=str(n),
                    intent="initial",
                    scan_id=str(n),
                    slots=[0.1],
                    input_tokens=100,
                    policy_version=1,
                )
                for n, t in enumerate(targets)
            ]
            db.add_all(assessments)
            await db.flush()
            count = Counter()

            @event.listens_for((await db.connection()).sync_connection, "before_cursor_execute")
            def count_sql(conn, cursor, statement, parameters, context, many):
                count[statement.split(None, 1)[0].upper()] += 1

            for case, t, a in zip(cases, targets, assessments, strict=True):
                t.current_id = a.id
                count.clear()
                start = time.perf_counter()
                await group(db, t, case.verdicts, case.evidence)
                await db.flush()
                measured.append((time.perf_counter() - start) * 1000)
                reads.append(count["SELECT"])
                statements.append(sum(count.values()))
                assignments.append(t.primary_issue)
            await db.rollback()
    finally:
        await engine.dispose()
    return {
        **evaluate(cases, assignments),
        "assignment_ms": summary(measured),
        "selects": summary(reads),
        "statements": summary(statements),
    }


def main():
    """Report synthetic performance and pair counts separately from real pilot evidence."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=1129)
    parser.add_argument("--database", action="store_true")
    args = parser.parse_args()
    if not 2 <= args.cases <= (5000 if args.database else 50000):
        parser.error("Use 2–5000 cases with the database or up to 50000 offline.")
    cases = examples(args.cases, args.seed)
    result = {
        "synthetic": True,
        "seed": args.seed,
        "count": len(cases),
        "exact": replay(cases, structural=False),
        "without_memory": replay(cases, structural=True, remember=False),
        "bounded": replay(cases, structural=True),
    }
    if args.database:
        result["postgres"] = asyncio.run(database(cases))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
