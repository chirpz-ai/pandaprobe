"""Short-lived availability beacons. No customer data or credentials in the payload."""

import asyncio
from typing import Literal

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.infrastructure.redis.miner import PREFIX

DispatchState = Literal["ready", "configuration_error", "egress_disabled", "worker_offline", "unknown"]
PRIORITY = ("ready", "configuration_error", "egress_disabled")


def _key(state: str) -> str:
    return f"{PREFIX}worker:all:{state}"


async def pulse(client: Redis, state: DispatchState) -> None:
    """Any healthy replica can cover the fleet during a rolling update."""
    await client.set(_key(state), 1, ex=90)


async def dispatch_status(client: Redis) -> DispatchState:
    """An unavailable cache must not conceal historical results or block Pause."""
    try:
        async with asyncio.timeout(0.15):
            flags = await client.mget([_key(state) for state in PRIORITY])
        for state, present in zip(PRIORITY, flags, strict=True):
            if present:
                return state
        return "worker_offline"
    except (TimeoutError, RedisError, OSError):
        return "unknown"
