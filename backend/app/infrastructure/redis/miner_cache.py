"""Disposable private map and link cache. Authorization always precedes lookup."""

import asyncio
import base64
from hashlib import sha256
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError


class ProjectionCache:
    """Immutable keys bind one view, layout, ranking, project and commit clock.

    Only compact map records and edges are admitted. The shared client decodes
    UTF-8, so binary values use ASCII. A stale builder can only fill an obsolete
    key. Readers verify the database watermark again before sending the body.
    """

    TTL = 30
    MAX_BYTES = 1_600_000

    def __init__(self, client: Redis | None, project: UUID, snapshot: str, resource: str):
        self.client = client
        suffix = sha256(resource.encode("utf-8")).hexdigest()
        self.key = f"pp:miner:{project}:map-v1:{snapshot}:{suffix}"

    async def get(self) -> bytes | None:
        """A cache miss, corruption, or outage never changes a query result."""
        if self.client is None:
            return None
        try:
            async with asyncio.timeout(0.12):
                payload = await self.client.get(self.key)
            if payload and len(payload) <= 4 * self.MAX_BYTES // 3 + 64:
                value = base64.b64decode(payload, validate=True)
                if len(value) > 32 and sha256(value[32:]).digest() == value[:32]:
                    return value[32:]
        except (RedisError, TimeoutError, ValueError):
            return None
        return None

    async def put(self, value: bytes) -> None:
        """Bound the memory footprint and avoid extending a stale entry's life."""
        if self.client is None or not value or len(value) > self.MAX_BYTES:
            return
        payload = base64.b64encode(sha256(value).digest() + value)
        try:
            async with asyncio.timeout(0.12):
                await self.client.set(self.key, payload, ex=self.TTL, nx=True)
        except (RedisError, TimeoutError):
            return
