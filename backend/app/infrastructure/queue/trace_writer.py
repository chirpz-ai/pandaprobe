"""An isolated, single-connection trace writer for serial Celery pool processes.

The event loop and engine have the same lifetime. Neither is created in the
parent before forking or shared with the independent Miner worker.
"""

from __future__ import annotations

import asyncio
import os
from contextvars import Context, copy_context
from typing import Any

from celery.signals import task_prerun, worker_process_init, worker_process_shutdown, worker_shutdown
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.logging import logger
from app.registry.settings import settings


async def persist_trace(payload: dict[str, Any], sessions: async_sessionmaker[AsyncSession]) -> dict[str, str]:
    """Persist the trace, spans and any pending Miner work in a fresh transaction."""
    from app.core.traces.entities import Trace
    from app.infrastructure.db.repositories.trace_repo import TraceRepository

    trace = Trace.model_validate(payload)
    async with sessions.begin() as session:
        await TraceRepository(session).upsert_trace(trace)
    logger.info("trace_persisted", trace_id=str(trace.trace_id))
    return {"trace_id": str(trace.trace_id), "status": "persisted"}


class TraceWriter:
    """Run one persist at a time without sharing task context or ORM sessions."""

    def __init__(self) -> None:
        self.runner = asyncio.Runner(loop_factory=asyncio.new_event_loop)
        # Runner lazily retains its initial context. Keep the first task's
        # identifiers out of this long-lived object as well.
        Context().run(self.runner.get_loop)
        self.engine = create_async_engine(
            settings.DATABASE_URL,
            pool_size=1,
            max_overflow=0,
            pool_pre_ping=True,
            pool_recycle=1800,
        )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    def write(self, payload: dict[str, Any]) -> dict[str, str]:
        """Isolate request context even though the loop and connection are reused."""
        return self.runner.run(persist_trace(payload, self.sessions), context=copy_context())

    async def _dispose(self) -> None:
        # A Celery soft timeout can interrupt run_until_complete outside the
        # coroutine. Never allow the abandoned operation to resume on a retry.
        pending = asyncio.all_tasks() - {asyncio.current_task()}
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await self.engine.dispose()

    def close(self) -> None:
        """Close the connection on its owning event loop before stopping it."""
        try:
            self.runner.run(self._dispose(), context=Context())
        finally:
            self.runner.close()


_process: int | None = None
_writer: TraceWriter | None = None


@worker_process_init.connect
def enable_writer(**_kwargs: object) -> None:
    """Only serial prefork children and solo workers emit this signal."""
    global _process
    close_writer()
    enabled = settings.TRACE_WORKER_REUSE_CONNECTION and not settings.CELERY_TASK_ALWAYS_EAGER
    _process = os.getpid() if enabled else None


@worker_shutdown.connect
@worker_process_shutdown.connect
def close_writer(**_kwargs: object) -> None:
    """Retire a worker's idle connection on graceful shutdown or failure."""
    global _writer
    writer, _writer = _writer, None
    if writer and _process == os.getpid():
        try:
            writer.close()
        except Exception as exc:
            logger.warning("trace_writer_close_failed", error=type(exc).__name__)


@task_prerun.connect
def release_before_other_work(sender=None, **_kwargs: object) -> None:
    """Free the idle connection before this child opens a non-ingestion session."""
    if _writer and getattr(sender, "name", None) != "process_trace":
        close_writer()


def write_trace(payload: dict[str, Any], fallback: async_sessionmaker[AsyncSession]) -> dict[str, str]:
    """Use the original one-shot session outside a serial worker process."""
    global _writer
    if _process != os.getpid():
        return asyncio.run(persist_trace(payload, fallback))
    if _writer is None:
        _writer = TraceWriter()
    try:
        return _writer.write(payload)
    except BaseException:
        close_writer()
        raise
