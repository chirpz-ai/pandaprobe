"""Durable fleet-wide stop for Miner dispatch, independent of customer lifecycle."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.db.models import MinerDispatchModel as Change
from app.registry.exceptions import ConflictError


@dataclass(frozen=True, slots=True)
class DispatchControl:
    """The empty log adds no restriction to worker configuration or consent."""

    revision: int = 0
    suspended: bool = False
    changed_at: datetime | None = None


def blocked():
    """Read from the primary in the final authorization query, never a cache."""
    latest = select(Change.suspended).order_by(Change.revision.desc()).limit(1).scalar_subquery()
    return func.coalesce(latest, False)


async def current_control(db: AsyncSession) -> DispatchControl:
    """Read the last committed operator decision."""
    row = await db.scalar(select(Change).order_by(Change.revision.desc()).limit(1))
    return DispatchControl(row.revision, row.suspended, row.changed_at) if row else DispatchControl()


async def dispatch_fence(db: AsyncSession) -> None:
    """Order short authorization transactions against global suspension.

    The next READ COMMITTED statement observes an operator that held the
    exclusive lock. Parallel dispatches share an advisory lock so that there
    is no fleet-wide row to update or tuple lock to maintain at provider QPS.
    """
    await db.execute(text("SELECT pg_advisory_xact_lock_shared(hashtextextended('pandaprobe:miner:dispatch', 0))"))


async def control_dispatch(
    db: AsyncSession, *, suspend: bool, expected_revision: int | None = None
) -> DispatchControl:
    """Suspend or resume dispatch without altering project consent or activation."""
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('pandaprobe:miner:dispatch', 0))"))
    state = await current_control(db)
    if (not suspend or expected_revision is not None) and expected_revision != state.revision:
        raise ConflictError("Review the current Miner suspension revision before clearing it.")
    if state.suspended == suspend:
        return state
    change = Change(suspended=suspend)
    db.add(change)
    await db.flush()
    return DispatchControl(change.revision, change.suspended, change.changed_at)
