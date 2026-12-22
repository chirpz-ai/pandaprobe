"""Verify Compose configuration, worker health and backend runtime settings."""

import asyncio
import json
import runpy
import signal
import subprocess
import sys
import time
from contextlib import nullcontext
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
import yaml
from dotenv import dotenv_values

from app.registry.settings import Settings

BACKEND = Path(__file__).resolve().parents[2]


def test_worker_stall_grace_is_configurable_and_positive(monkeypatch):
    from pydantic import ValidationError

    key = "MINER_WORKER_STALL_GRACE_SECONDS"
    monkeypatch.delenv(key, raising=False)
    assert Settings(_env_file=None).MINER_WORKER_STALL_GRACE_SECONDS == 300
    monkeypatch.setenv(key, "420")
    assert Settings(_env_file=None).MINER_WORKER_STALL_GRACE_SECONDS == 420
    monkeypatch.setenv(key, "0")
    with pytest.raises(ValidationError, match=key):
        Settings(_env_file=None)


def test_cloud_run_probe_tracks_the_local_worker_heartbeat():
    from app.infrastructure.queue.miner import _STALE_SECONDS, _Progress, _health_server

    progress = _Progress()

    def probe(path="/health"):
        client = HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            client.request("GET", path)
            response = client.getresponse()
            return response.status, response.read()
        finally:
            client.close()

    with _health_server(progress, 0) as port:
        assert probe("/")[0] == 404
        assert probe() == (503, b"starting")
        progress.last_heartbeat = time.monotonic()
        assert probe() == (200, b"ok")
        progress.last_heartbeat -= _STALE_SECONDS
        assert probe() == (503, b"dispatch loop stalled")
        progress.last_heartbeat = time.monotonic()
        assert probe() == (200, b"ok")
        progress.stopping = True
        assert probe() == (503, b"stopping")
    with pytest.raises(ConnectionRefusedError):
        probe()


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.dev.yml"])
def test_compose_services_share_settings_but_isolate_credentials(name, monkeypatch):
    services = yaml.safe_load((BACKEND.parent / name).read_text())["services"]
    template = dotenv_values(BACKEND / ".env.example")
    for key, value in template.items():
        monkeypatch.setenv(key, value)
    config = Settings(_env_file=None)
    assert not config.GEMINI_API_KEY and not config.MINER_DIGEST_KEY
    assert config.EVAL_DECISION_MODEL == "gemini/gemini-decision-2"
    assert config.POSTGRES_HOST == "postgres" and config.REDIS_HOST == "redis"

    # Compose environment entries override the shared env_file, even if empty.
    unrelated = {
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "SUPABASE_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "POSTHOG_API_KEY",
        "RESEND_API_KEY",
        "ATTIO_API_KEY",
    }
    shared = {
        **template,
        **dict.fromkeys(unrelated, "private"),
        "GEMINI_API_KEY": "test-only",
        "MINER_DIGEST_KEY": "x" * 64,
    }
    for role in ("app", "worker", "beat", "miner"):
        service = services[role]
        assert service["env_file"] == services["app"]["env_file"]
        assert service["restart"] == "on-failure"
        overrides = dict(entry.split("=", 1) for entry in service["environment"])
        env = shared | overrides
        assert env["GEMINI_API_KEY"] == "test-only"
        assert env["POSTGRES_HOST"] == "postgres" and env["REDIS_HOST"] == "redis"
        if role == "miner":
            assert "profiles" not in service and "gcloud" not in str(service)
            assert service["command"] == ["/app/.venv/bin/python", "-m", "app.infrastructure.queue.miner"]
            assert service["depends_on"]["app"]["condition"] == "service_healthy"
            assert env["PORT"] == "8080" and "ports" not in service
            assert service["healthcheck"]["test"][-1] == "http://127.0.0.1:8080/health"
            assert env["MINER_DIGEST_KEY"] == "x" * 64
            assert not any(key.startswith("LOG_") for key in overrides)
            if name == "docker-compose.dev.yml":
                assert "./backend/logs:/app/logs" in service["volumes"]
            assert not any(env[key] for key in unrelated)
        else:
            assert not env["MINER_DIGEST_KEY"]


@pytest.mark.parametrize("environment", ["development", "staging", "production"])
def test_miner_uses_standard_console_and_daily_file_logging(tmp_path, environment):
    """Exercise the worker's logger with a fresh process and no deployment overrides."""
    process = subprocess.run(
        [
            sys.executable,
            "-c",
            "from app.infrastructure.queue.miner import logger\n"
            "logger.info('miner_worker_ready')\n"
            "logger.warning('miner_dispatch_unavailable')",
        ],
        cwd=tmp_path,
        env={"APP_ENV": environment, "PYTHONPATH": str(BACKEND), "LITELLM_LOCAL_MODEL_COST_MAP": "True"},
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    files = list((tmp_path / "logs").glob(f"{environment}-*.jsonl"))
    assert files
    messages = [json.loads(line)["msg"] for path in files for line in path.read_text().splitlines()]
    assert "miner_dispatch_unavailable" in process.stdout
    assert any("miner_dispatch_unavailable" in message for message in messages)
    assert ("miner_worker_ready" in process.stdout) == (environment != "production")
    assert any("miner_worker_ready" in message for message in messages) == (environment != "production")


@pytest.mark.parametrize("missing", ["GEMINI_API_KEY", "MINER_DIGEST_KEY", None])
async def test_worker_lifetime_follows_readiness_and_drains_before_closing(monkeypatch, missing):
    """A slow evaluation and pending maintenance must not gate the service heartbeat."""
    import litellm

    from app.infrastructure import llm
    from app.infrastructure.queue import miner
    from app.services.miner_worker_service import MinerWorker

    monkeypatch.setattr(miner.settings, "GEMINI_API_KEY", "synthetic")
    monkeypatch.setattr(miner.settings, "MINER_DIGEST_KEY", "d" * 64)
    if missing:
        monkeypatch.setattr(miner.settings, missing, "")
    monkeypatch.delenv("GEMINI_API_BASE", raising=False)
    monkeypatch.setenv("PORT", "8080")
    probe = Mock(return_value=nullcontext())
    monkeypatch.setattr(miner, "_health_server", probe)
    handlers = {}
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", handlers.__setitem__)
    redis = MagicMock()
    monkeypatch.setattr(miner.redis, "from_url", redis)
    monkeypatch.setattr(miner, "async_session_factory", MagicMock())
    monkeypatch.setattr(miner, "engine", AsyncMock())
    model_engine = Mock(return_value=AsyncMock())
    close_clients = AsyncMock()
    monkeypatch.setattr(litellm, "close_litellm_async_clients", close_clients)
    monkeypatch.setattr(llm, "LLMEngine", model_engine)
    monkeypatch.setattr(miner, "restrict_provider_logging", Mock())
    monkeypatch.setattr(miner, "_monitor", AsyncMock())
    monkeypatch.setattr(miner, "pulse", AsyncMock())
    started, release = asyncio.Event(), asyncio.Event()

    async def maintenance(stop, work):
        await stop.wait()

    monkeypatch.setattr(miner, "_housekeeping", AsyncMock(side_effect=maintenance))

    async def fill(worker, group):
        assert worker.provider is model_engine.return_value.decide
        if not started.is_set():
            group.create_task(worker.provider("state", "bundle"))
            await started.wait()
        return 0

    async def finish(*args):
        started.set()
        await release.wait()
        close_clients.assert_not_awaited()
        miner.engine.dispose.assert_not_awaited()

    model_engine.return_value.decide.side_effect = finish
    monkeypatch.setattr(MinerWorker, "fill_slots", fill)

    async def tick(stop, delay):
        progress, port = probe.call_args.args
        assert port == 8080 and progress.status() == (200, b"ok")
        if not missing and miner.pulse.await_count == 1:
            # Advance one heartbeat interval with the same scan still in flight.
            progress.last_heartbeat -= miner._PULSE_SECONDS
            return
        handlers[signal.SIGTERM]()
        assert stop.is_set() and progress.stopping
        release.set()

    monkeypatch.setattr(miner, "_sleep", tick)
    async with asyncio.timeout(5):
        await miner.run()
    assert miner.pulse.await_count == (1 if missing else 2)
    miner.pulse.assert_awaited_with(
        redis.return_value.__aenter__.return_value, "configuration_error" if missing else "ready"
    )
    if missing:
        model_engine.assert_not_called()
        close_clients.assert_not_awaited()
        miner.restrict_provider_logging.assert_not_called()
    else:
        model_engine.assert_called_once()
        miner.restrict_provider_logging.assert_called_once()
        model_engine.return_value.decide.assert_awaited_once()
        close_clients.assert_awaited_once()
    miner._housekeeping.assert_awaited_once()
    miner.engine.dispose.assert_awaited_once()


def test_configured_provider_and_digest_secrets_stay_out_of_settings_repr():
    config = Settings(_env_file=None, GEMINI_API_KEY="private-provider", MINER_DIGEST_KEY="private-digest" * 4)
    assert "private-provider" not in repr(config) and "private-digest" not in repr(config)


def test_worker_requires_independent_digest_secret_before_sending(monkeypatch):
    from app.infrastructure.queue.miner import readiness
    from app.registry.settings import settings

    monkeypatch.setattr(settings, "GEMINI_API_KEY", "provider" * 6)
    for invalid in ("", "x" * 31, " " * 64, settings.GEMINI_API_KEY):
        monkeypatch.setattr(settings, "MINER_DIGEST_KEY", invalid)
        assert readiness() == "configuration_error"
    monkeypatch.setattr(settings, "MINER_DIGEST_KEY", "d" * 64)
    assert readiness() == "ready"
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "rotated")
    assert readiness() == "ready"


@pytest.mark.parametrize(
    ("process_env", "base_env", "expected"),
    [
        (None, None, "development"),
        (None, "staging", "staging"),
        ("production", "development", "production"),
        ("test", None, "test"),
    ],
)
def test_host_uses_only_the_selected_environments_credentials(tmp_path, monkeypatch, process_env, base_env, expected):
    monkeypatch.chdir(tmp_path)
    for key in ("APP_ENV", "GEMINI_API_KEY", "MINER_DIGEST_KEY"):
        monkeypatch.delenv(key, raising=False)
    if process_env:
        monkeypatch.setenv("APP_ENV", process_env)
    if base_env:
        (tmp_path / ".env").write_text(f"APP_ENV={base_env}\n")
    (tmp_path / ".env.development").write_text("GEMINI_API_KEY=local\nMINER_DIGEST_KEY=local-only\n")
    (tmp_path / ".env.staging").write_text("GEMINI_API_KEY=staging\n")
    # Load a fresh settings module as the host process would at startup.
    config = runpy.run_path(str(BACKEND / "app/registry/settings.py"))["settings"]
    assert config.APP_ENV.value == expected
    assert config.GEMINI_API_KEY == {"development": "local", "staging": "staging"}.get(expected, "")
    assert config.MINER_DIGEST_KEY == ("local-only" if expected == "development" else "")


def test_worker_database_secret_survives_driver_and_alembic_parsing(monkeypatch):
    """The worker pool receives the unescaped Secret Manager value."""
    from alembic import context
    from alembic.config import Config
    from sqlalchemy.engine import make_url

    from app.registry.settings import settings

    for key, value in {
        "POSTGRES_HOST": "db.internal",
        "POSTGRES_USER": "work@project",
        "POSTGRES_DB": "synthetic",
        "POSTGRES_PASSWORD": "example@1/a%b%20c:#?+",
    }.items():
        monkeypatch.setattr(settings, key, value)

    def check(url, driver):
        parsed = make_url(url)
        assert parsed.drivername == driver
        assert parsed.username == settings.POSTGRES_USER and parsed.password == settings.POSTGRES_PASSWORD
        assert parsed.host == settings.POSTGRES_HOST and parsed.database == settings.POSTGRES_DB

    check(settings.DATABASE_URL, "postgresql+asyncpg")
    check(settings.DATABASE_URL_SYNC, "postgresql+psycopg2")
    config = Config()
    monkeypatch.setattr(context, "config", config, raising=False)
    monkeypatch.setattr(context, "is_offline_mode", lambda: True)
    monkeypatch.setattr(context, "configure", lambda **kwargs: check(kwargs["url"], "postgresql+psycopg2"))
    monkeypatch.setattr(context, "begin_transaction", nullcontext)
    monkeypatch.setattr(context, "run_migrations", lambda: None)
    runpy.run_path(str(BACKEND / "migrations/env.py"))
    check(config.get_section(config.config_ini_section)["sqlalchemy.url"], "postgresql+psycopg2")
    assert settings.POSTGRES_PASSWORD not in repr(settings)
