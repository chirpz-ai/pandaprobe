"""Task isolation for Celery's ingestion path."""

import asyncio
from contextvars import ContextVar
from types import SimpleNamespace

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from app.infrastructure.queue import trace_writer as writer
from app.registry.settings import settings


@pytest.fixture(autouse=True)
def lifecycle(monkeypatch):
    monkeypatch.setattr(settings, "TRACE_WORKER_REUSE_CONNECTION", True)
    monkeypatch.setattr(settings, "CELERY_TASK_ALWAYS_EAGER", False)
    monkeypatch.setattr(writer, "_process", None)
    monkeypatch.setattr(writer, "_writer", None)
    yield
    writer.close_writer()


def test_reuse_does_not_retain_context_or_other_task_connections(monkeypatch):
    current = ContextVar("request", default=None)

    async def persist(data, sessions):
        previous = current.get()
        current.set(data["id"])
        return previous, asyncio.get_running_loop(), sessions

    monkeypatch.setattr(writer, "persist_trace", persist)
    writer.enable_writer()
    before, loop, factory = writer.write_trace({"id": "first"}, None)
    assert not loop.is_closed() and before is None
    writer.release_before_other_work(SimpleNamespace(name="process_trace"))
    assert writer.write_trace({"id": "second"}, None) == (None, loop, factory)
    assert factory.kw["bind"].pool.size() == 1
    writer.release_before_other_work(SimpleNamespace(name="execute_eval_run"))
    assert loop.is_closed() and writer._writer is None


@pytest.mark.parametrize(
    "flag,value",
    [("TRACE_WORKER_REUSE_CONNECTION", False), ("CELERY_TASK_ALWAYS_EAGER", True)],
)
def test_one_shot_session_in_eager_mode_and_with_pool_disabled(monkeypatch, flag, value):
    async def persist(data, sessions):
        return asyncio.get_running_loop(), sessions

    monkeypatch.setattr(writer, "persist_trace", persist)
    monkeypatch.setattr(settings, flag, value)
    writer.enable_writer()
    loop, factory = writer.write_trace({}, "fallback")
    assert loop.is_closed() and writer._writer is None and factory == "fallback"


def test_interrupted_writer_cancels_abandoned_work_before_reuse(monkeypatch):
    events = []

    async def pending():
        try:
            await asyncio.sleep(3600)
            events.append("resumed")
        finally:
            events.append("cancelled")

    async def fail(*_):
        asyncio.create_task(pending())
        await asyncio.sleep(0)
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(writer, "persist_trace", fail)
    writer.enable_writer()
    with pytest.raises(SoftTimeLimitExceeded):
        writer.write_trace({}, None)
    assert events == ["cancelled"] and writer._writer is None

    async def normal(*_):
        return "ok"

    monkeypatch.setattr(writer, "persist_trace", normal)
    assert writer.write_trace({}, None) == "ok"
