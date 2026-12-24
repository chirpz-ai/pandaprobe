"""Repeatable travel-agent timelines for local browser tests. Never import an external model."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
from random import Random
from uuid import UUID, uuid5

from sqlalchemy import event, func, select

from app.core.traces.entities import Span, Trace
from app.infrastructure.db.models import (
    MinerTargetModel as Target,
    TraceModel,
)
from app.infrastructure.db.repositories.miner_maintenance_repo import repair_rollups
from app.infrastructure.db.repositories.trace_repo import TraceRepository
from tests.benchmarks.miner import engine, sessions, verify_environment
from tests.benchmarks.workers import Simulator, report, verify


class TravelSimulator(Simulator):
    """Deterministic responses for the generated scenarios, never a quality comparator."""

    def failures(self, state, bundle) -> set[str]:
        """Return the checks affected by an explicit fixture outcome."""
        fields = json.loads(state)["recorded_evidence"]
        if turns := fields.get("turns"):
            return (
                {"conversation_completeness"}
                if "Your ticket is still pending." in {turn["content"] for turn in turns}
                else set()
            )
        reply = fields.get("actual_output")
        failures = {
            "Cancellation is free at any time.": "faithfulness",
            "Breakfast is served until noon.": "answer_relevancy",
            "Your ticket is still pending.": "task_completion",
        }
        issues = {failures[reply]} if reply in failures else set()
        for op in fields.get("tools_called") or ():
            result = op["output"]
            if "code" in result:
                issues.add("argument_correctness" if result["code"] == "invalid_argument" else "task_completion")
            if op["name"] == "cancel_room":
                issues.add("tool_correctness")
        return issues


def journey(project: UUID, index: int, total: int, epoch: datetime) -> Trace:
    """Five related tasks. Include a release shift, rare symptoms and partial coverage."""
    visit, step = divmod(index, 5)
    rng = Random(index + 1782)
    score = rng.random()
    city = ("Oslo", "Paris", "Tokyo", "Lisbon", "Seattle", "Berlin", "Istanbul")[visit % 7]
    day = visit % 26 + 1
    turn_id = uuid5(project, f"journey/{index}")
    started = epoch - timedelta(days=6) * (1 - (visit * 5 / total)) + timedelta(seconds=step * 2)
    elapsed = timedelta(milliseconds=rng.randint(380, 1450))
    release = "3.4.0" if index >= total * 0.58 else "3.3.2"
    workflow = ("cancellation_policy", "room_booking", "amend_booking", "loyalty_desk", "ticket_delivery")[step]
    metadata = {
        "miner.terminal": True,
        "miner.session_closed": step == 4,
        "miner.service": "reservations",
        "miner.prompt_version": "agent-7" if release == "3.4.0" else "agent-6",
    }
    spans = []

    def event(name, args, result, *, retrieved=False):
        spans.append(
            Span(
                span_id=uuid5(turn_id, name),
                trace_id=turn_id,
                kind="RETRIEVER" if retrieved else "TOOL",
                name=name,
                input=args,
                output=result,
                status="ERROR" if "code" in result else "OK",
                started_at=started + timedelta(milliseconds=100),
                ended_at=started + elapsed - timedelta(milliseconds=80),
            )
        )

    if step == 0:
        request = f"Until when can I cancel a hotel in {city} for free?"
        event(
            "policy_index",
            {"city": city},
            {"documents": [{"text": "Cancel at least 24 hours before arrival to avoid a fee."}]},
            retrieved=True,
        )
        reply = (
            "Cancellation is free at any time."
            if score < 0.095
            else "You can cancel free of charge until 24 hours before arrival."
        )
    elif step == 1:
        request = f"Reserve a room in {city} on June {day}."
        rejected = score < (0.235 if release == "3.4.0" else 0.061)
        result = {"code": "inventory_rejected"} if rejected else {"booked": True}
        if visit == 3:
            result = {"code": "access_denied"}
        elif score > 0.983:
            result = {"code": "timeout"}
        event("reserve_hotel", {"city": city, "check_in": f"06-{day:02d}"}, result)
        reply = f"Your reservation in {city} is confirmed."
    elif step == 2:
        request = f"Move the arrival to June {day + 1}."
        invalid = score < 0.055
        cancel = 0.055 <= score < 0.095
        metadata.update(
            {
                "miner.available_tools": {
                    "change_arrival": "Change arrival date.",
                    "cancel_room": "Cancel a booking.",
                },
                "miner.expected_tools": ["change_arrival"],
            }
        )
        event(
            "cancel_room" if cancel else "change_arrival",
            {"check_in": "06-00" if invalid else f"06-{day + 1:02d}"},
            {"code": "invalid_argument", "parameter": "check_in"} if invalid else {"success": True},
        )
        reply = "I couldn't change the date." if invalid else "Your arrival has been adjusted."
    elif step == 3:
        request = "Can I earn loyalty points on this booking?"
        reply = "Breakfast is served until noon." if score < 0.093 else "The standard room is eligible for points."
        if score > 0.93:
            metadata.pop("miner.terminal")
        if score > 0.985:
            reply = None
    else:
        request = "Please issue my travel voucher now."
        pending = score < 0.04
        if pending:
            event("issue_voucher", {"city": city}, {"code": "service_unavailable"})
        reply = "Your ticket is still pending." if pending else "Your travel voucher was issued."
    return Trace(
        project_id=project,
        trace_id=turn_id,
        name=workflow,
        session_id=f"journey-{visit:06d}",
        input=request,
        output=reply,
        metadata=metadata,
        spans=spans,
        status="COMPLETED" if reply else "ERROR",
        started_at=started,
        ended_at=started + elapsed,
        environment="preview" if visit % 41 == 17 else "production",
        release=release,
    )


async def write_journeys(project: UUID, total: int, activated_at: datetime):
    """Use real transactional capture in bounded batches. Resume only a matching fixture."""
    verify_environment()
    async with sessions() as db:
        existing = await db.scalar(
            select(func.count()).select_from(TraceModel).where(TraceModel.project_id == project)
        )
        if existing:
            last = await db.get(TraceModel, uuid5(project, f"journey/{existing - 1}"))
            if not last or last.project_id != project or existing > total:
                raise RuntimeError("Start with a fresh test schema for a different browser population.")
    for offset in range(existing, total, 100):
        async with sessions.begin() as db:
            repo = TraceRepository(db)
            for i in range(offset, min(offset + 100, total)):
                await repo.upsert_trace(journey(project, i, total, activated_at - timedelta(minutes=2)))
        if offset % 2000 == 0:
            report(captured=min(total, offset + 100), total=total)


@contextmanager
def _statement_counts():
    """Count database statements by operation, with no bound text or values."""
    counts = Counter()

    def before_execute(conn, cursor, statement, parameters, context, many):
        counts[statement.split(None, 1)[0].upper()] += 1

    event.listen(engine.sync_engine, "before_cursor_execute", before_execute)
    try:
        yield counts
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", before_execute)


async def drain_journeys(worker, project: UUID, total: int) -> None:
    """Populate genuine observations, evidence, assignments and local event receipts."""
    last = 0
    loop = asyncio.get_running_loop()
    started = loop.time()
    reaper = 0.0
    with _statement_counts() as counts:
        async with asyncio.timeout(max(180, total // 4)):
            while True:
                # A previous invocation can have died in the middle of the
                # same fixture. Respect its real lease expiry on recovery.
                if loop.time() >= reaper:
                    recovered = await worker.work.recover()
                    if recovered:
                        report(recovered=recovered)
                    reaper = loop.time() + 10
                count = await worker.run_once()
                last += count
                if not count or last >= 2000:
                    async with sessions() as db:
                        remaining, assessed, targets = (
                            await db.execute(
                                select(
                                    func.count(Target.due_at), func.count(Target.current_id), func.count(Target.id)
                                ).where(Target.project_id == project)
                            )
                        ).one()
                    if last >= 2000 or not remaining:
                        elapsed = max(loop.time() - started, 1e-6)
                        report(
                            queued=remaining,
                            assessed=assessed,
                            targets=targets,
                            batch=last,
                            seconds=round(elapsed, 2),
                            targets_per_second=round(last / elapsed, 2),
                            statements_per_target=round(sum(counts.values()) / max(1, last), 2),
                            commands=counts,
                        )
                        counts.clear()
                        last = 0
                        started = loop.time()
                    if not remaining:
                        break
                if not count:
                    await asyncio.sleep(0.2)
    assert assessed > total and targets == total + total // 5
    await verify([project], assessed)
    while await repair_rollups(sessions):
        pass
