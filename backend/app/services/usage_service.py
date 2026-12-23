"""Real-time usage tracking via Redis with PostgreSQL durability.

The hot path (trace ingestion, eval creation) uses atomic Redis
operations for quota enforcement.  A periodic Celery task syncs the
Redis counters into the ``usage_records`` table for billing.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

import redis.asyncio as aioredis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.billing.entities import (
    DECISION_KEYS,
    MinerBreakdown,
    ProjectUsage,
    Subscription,
    UsageRecord,
    UsageSummary,
)
from app.core.billing.plans import get_plan_config
from app.infrastructure.db.repositories.billing_repo import BillingRepository
from app.infrastructure.db.repositories.decision_usage_repo import DecisionLedger
from app.logging import logger
from app.registry.constants import (
    SUB_CACHE_PREFIX,
    SUB_CACHE_TTL,
    USAGE_KEY_BUFFER_DAYS,
    USAGE_KEY_PREFIX,
    SubscriptionPlan,
    SubscriptionStatus,
    UsageCategory,
)
from app.registry.exceptions import QuotaExceededError
from app.registry.settings import settings

_ORIGINAL = ("traces", "trace_evals", "session_evals")


def _project_fields(raw: dict[str, str] | dict[str, int]) -> dict[UUID, dict[str, int]]:
    """Only original usage keys with valid, scoped project identifiers are checkpointed."""
    result: dict[UUID, dict[str, int]] = {}
    for key, value in raw.items():
        project, _, category = key.partition(":")
        if category in _ORIGINAL:
            result.setdefault(UUID(project), {})[category] = int(value)
    return result


def _period_counts(raw: dict[str, str], saved: UsageRecord | None) -> dict[str, int]:
    stored = saved.counts if saved else {}
    return {
        category.value: (
            stored.get(category.value, 0)
            if category.value in DECISION_KEYS
            else int(raw.get(category.value, stored.get(category.value, 0)))
        )
        for category in UsageCategory
    }


# Lua script: atomic check-and-increment with optional hard limit.
#   KEYS[1] = usage hash key
#   KEYS[2] = retry-deduplication key
#   KEYS[3] = project breakdown for the same period
#   ARGV[1] = field name (e.g. "traces")
#   ARGV[2] = increment amount
#   ARGV[3] = hard limit (-1 = unlimited / no check)
#   ARGV[4] = TTL in seconds for the hash key
#   ARGV[5] = TTL in seconds for the retry-deduplication key
#   ARGV[6] = optional project identifier
#   ARGV[7] = cold-start checkpoint, supplied only if Redis requested recovery
# Returns the new counter value, -1 for rejection or -2 to load a checkpoint.
_CHECK_AND_INCREMENT_LUA = """
local cached_result = redis.call('GET', KEYS[2])
if cached_result then
    return tonumber(cached_result)
end
-- A decision-only Redis projection doesn't imply the three original
-- counters survived. Restore them on demand without an extra DB read on
-- the normal ingestion path. Recheck inside Lua after loading the snapshot.
local original = redis.call('HMGET', KEYS[1], 'traces', 'trace_evals', 'session_evals')
local restore_org = not original[1] and not original[2] and not original[3]
local restore_projects = ARGV[6] ~= '' and redis.call('EXISTS', KEYS[3]) == 0
if restore_org or restore_projects then
    if not ARGV[7] then return -2 end
    local saved = cjson.decode(ARGV[7])
    if restore_org then
        for k,v in pairs(saved[1]) do
            if v > 0 then redis.call('HSETNX', KEYS[1], k, v) end
        end
        redis.call('EXPIRE', KEYS[1], tonumber(ARGV[4]))
    end
    if restore_projects then
        for k,v in pairs(saved[2]) do
            if v > 0 then redis.call('HSETNX', KEYS[3], k, v) end
        end
        redis.call('EXPIRE', KEYS[3], tonumber(ARGV[4]))
    end
end
local limit = tonumber(ARGV[3])
if limit >= 0 then
    local counts = redis.call('HMGET', KEYS[1], 'traces', 'trace_evals', 'session_evals', 'decision_trace_evals', 'decision_session_evals')
    local total = tonumber(counts[1] or 0) + tonumber(counts[2] or 0) + tonumber(counts[3] or 0) + tonumber(counts[4] or 0) + tonumber(counts[5] or 0)
    if total + tonumber(ARGV[2]) > limit then
        redis.call('SET', KEYS[2], '-1', 'EX', tonumber(ARGV[5]))
        return -1
    end
end
local current = redis.call('HINCRBY', KEYS[1], ARGV[1], tonumber(ARGV[2]))
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[4]))
if ARGV[6] ~= '' then
    redis.call('HINCRBY', KEYS[3], ARGV[6]..':'..ARGV[1], tonumber(ARGV[2]))
    redis.call('EXPIRE', KEYS[3], tonumber(ARGV[4]))
end
redis.call('SET', KEYS[2], tostring(current), 'EX', tonumber(ARGV[5]))
return current
"""

_ROLLBACK_INCREMENT_LUA = """
local cached_result = redis.call('GET', KEYS[2])
if cached_result then
    return tonumber(cached_result)
end
local current = tonumber(redis.call('HGET', KEYS[1], ARGV[1]) or '0')
if current >= tonumber(ARGV[2]) then
    current = redis.call('HINCRBY', KEYS[1], ARGV[1], -tonumber(ARGV[2]))
    local field = ARGV[4]..':'..ARGV[1]
    if ARGV[4] ~= '' and tonumber(redis.call('HGET', KEYS[3], field) or '0') >= tonumber(ARGV[2]) then
        redis.call('HINCRBY', KEYS[3], field, -tonumber(ARGV[2]))
    end
end
redis.call('SET', KEYS[2], tostring(current), 'EX', tonumber(ARGV[3]))
return current
"""

_USAGE_RETRY_DEDUP_TTL_S = 60


class _CachedSubscription(Subscription):
    """Remember period collisions with the subscription to keep the hot path Redis-only."""

    additional_period: bool

    @property
    def usage_key(self) -> str:
        return UsageService._usage_key(self.org_id, self.current_period_start, additional=self.additional_period)


class UsageService:
    """Tracks billable actions with Redis atomicity and DB persistence."""

    def __init__(self, redis: aioredis.Redis, session: AsyncSession) -> None:
        self._redis = redis
        self._session = session

    # -- Public API -----------------------------------------------------------

    async def check_and_increment(
        self,
        org_id: UUID,
        category: UsageCategory | str,
        count: int = 1,
        *,
        project_id: UUID | None = None,
    ) -> int:
        """Atomically increment usage and enforce quota.

        HOBBY rejects requests that exceed its pooled allowance. STARTUP
        accepts overage, and ENTERPRISE and DEVELOPMENT have unlimited usage.

        Returns the new counter value after increment.
        """
        category = UsageCategory(category)
        if category.value in DECISION_KEYS:
            raise ValueError("Decision scans require a ledger settlement.")
        sub = await self._get_subscription_cached(org_id)

        if sub is None:
            raise QuotaExceededError("No active subscription found for this organization.")

        if sub.status not in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAST_DUE):
            raise QuotaExceededError("Your subscription is not active.")

        plan = get_plan_config(sub.plan)
        hard_limit = plan.included_events if not plan.pay_as_you_go else None

        usage_key = sub.usage_key
        retry_dedup_key = f"{usage_key}:retry:{uuid4().hex}"
        ttl = self._compute_ttl(sub.current_period_end)

        args = (
            _CHECK_AND_INCREMENT_LUA,
            3,
            usage_key,
            retry_dedup_key,
            f"{usage_key}:projects",
            category.value,
            str(count),
            str(hard_limit if hard_limit is not None else -1),
            str(ttl),
            str(_USAGE_RETRY_DEDUP_TTL_S),
            str(project_id or ""),
        )

        new_val = await self._redis.eval(*args)
        if new_val == -2:
            repo = BillingRepository(self._session)
            saved = await repo.get_current_usage_record(org_id, sub.current_period_start)
            projects = await repo.project_counts(org_id, sub.current_period_start) if project_id and saved else {}
            new_val = await self._redis.eval(*args, json.dumps([saved.counts if saved else {}, projects]))
        if new_val == -1:
            raise QuotaExceededError(
                f"This request would exceed the shared limit of {hard_limit} events for your {sub.plan} plan. "
                "Please upgrade to continue."
            )

        return int(new_val)

    async def rollback_increment(
        self,
        org_id: UUID,
        category: UsageCategory | str,
        count: int = 1,
        *,
        project_id: UUID | None = None,
    ) -> None:
        """Best-effort compensating decrement after a failed downstream operation.

        Swallows exceptions so a Redis hiccup never masks the original error.
        """
        try:
            category = UsageCategory(category)
            if category.value in DECISION_KEYS:
                return
            sub = await self._get_subscription_cached(org_id)
            if sub is None:
                return
            usage_key = sub.usage_key
            retry_dedup_key = f"{usage_key}:rollback-retry:{uuid4().hex}"
            await self._redis.eval(  # type: ignore[union-attr]
                _ROLLBACK_INCREMENT_LUA,
                3,
                usage_key,
                retry_dedup_key,
                f"{usage_key}:projects",
                category.value,
                str(count),
                str(_USAGE_RETRY_DEDUP_TTL_S),
                str(project_id or ""),
            )
        except Exception:
            logger.warning("rollback_increment_failed", org_id=str(org_id), category=str(category), count=count)

    async def get_current_usage(self, org_id: UUID) -> UsageSummary:
        """Return a snapshot of the current period's usage."""
        sub = await self._get_subscription_cached(org_id)
        if sub is None:
            return UsageSummary(
                plan=SubscriptionPlan.HOBBY,
                limits=get_plan_config(SubscriptionPlan.HOBBY),
                status=SubscriptionStatus.ACTIVE,
                period_start=datetime.now(timezone.utc),
                period_end=datetime.now(timezone.utc),
            )

        counts = await self.get_period_counts(org_id, sub.current_period_start)
        miner = MinerBreakdown()
        if counts["decision_trace_evals"] or counts["decision_session_evals"]:
            _, by_project, decisions = await DecisionLedger(self._session).organization_projects(
                org_id, sub.current_period_start, (counts["decision_trace_evals"], counts["decision_session_evals"])
            )
            counts["decision_trace_evals"], counts["decision_session_evals"] = decisions
            miner = MinerBreakdown(
                traces=sum(t for t, _ in by_project.values()), sessions=sum(s for _, s in by_project.values())
            )
        return UsageSummary(
            miner=miner,
            plan=SubscriptionPlan(sub.plan),
            status=SubscriptionStatus(sub.status),
            period_start=sub.current_period_start,
            period_end=sub.current_period_end,
            limits=get_plan_config(sub.plan),
            **counts,
        )

    async def get_period_counts(self, org_id: UUID, period_start: datetime) -> dict[str, int]:
        """Read the original live counters and committed decision settlements."""
        raw = await self._redis.hgetall(await self._period_key(org_id, period_start))  # type: ignore[union-attr]
        saved = await BillingRepository(self._session).get_current_usage_record(org_id, period_start)
        return _period_counts(raw, saved)

    async def _live_usage(self, usage_key: str) -> tuple[dict[str, str], dict[str, str]]:
        """Capture both Redis hashes in one transaction, including any completed rollback."""
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hgetall(usage_key)
            pipe.hgetall(f"{usage_key}:projects")
            totals, detail = await pipe.execute()
        return totals, detail

    async def billing_snapshot(
        self, org_id: UUID, period: datetime, saved: UsageRecord | None
    ) -> tuple[dict[str, int], list[ProjectUsage]]:
        """Serve pooled usage and its per-project breakdown from compatible snapshots."""
        raw, live = await self._live_usage(await self._period_key(org_id, period))
        counts = _period_counts(raw, saved)
        projects = _project_fields(live or await BillingRepository(self._session).project_counts(org_id, period))
        names, miner, decisions = await DecisionLedger(self._session).organization_projects(
            org_id, period, (counts["decision_trace_evals"], counts["decision_session_evals"])
        )
        counts["decision_trace_evals"], counts["decision_session_evals"] = decisions
        # Preserve historical totals without inventing a project or presenting
        # a rolled-back live category as more than its organization balance.
        available = {
            category
            for category in _ORIGINAL
            if sum(values.get(category, 0) for values in projects.values()) <= counts[category]
        }
        rows: list[ProjectUsage] = []
        for pid in sorted(names.keys() | miner.keys() | projects.keys()):
            t, s = miner.get(pid, (0, 0))
            original = {k: v for k, v in projects.get(pid, {}).items() if k in available}
            rows.append(
                ProjectUsage(
                    project_id=str(pid),
                    name=names.get(pid, "Deleted project"),
                    traces=original.get("traces", 0),
                    trace_evals=original.get("trace_evals", 0),
                    session_evals=original.get("session_evals", 0),
                    decision_trace_evals=t,
                    decision_session_evals=s,
                    miner_events=t + s,
                )
            )
        return counts, rows

    async def require_monitoring_allowed(self, org_id: UUID) -> None:
        """Raise ``QuotaExceededError`` if the org's plan doesn't permit monitors."""
        sub = await self._get_subscription_cached(org_id)
        if sub is None:
            raise QuotaExceededError("No active subscription found for this organization.")
        plan_cfg = get_plan_config(SubscriptionPlan(sub.plan))
        if not plan_cfg.monitoring_allowed:
            raise QuotaExceededError(f"Monitoring is not available on your {sub.plan} plan. Please upgrade.")

    async def sync_to_database(
        self, org_id: UUID, *, period_start: datetime | None = None, period_end: datetime | None = None
    ) -> None:
        """Persist Redis counters for the current or an explicitly selected period."""
        billing_repo = BillingRepository(self._session)
        if (period_start is None) != (period_end is None):
            raise ValueError("Both period bounds are required.")
        if period_start is None:
            sub = await billing_repo.get_subscription_by_org(org_id)
            if sub is None:
                return
            period_start, period_end = sub.current_period_start, sub.current_period_end

        usage_key = await self._period_key(org_id, period_start)
        await billing_repo.lock_usage_sync(usage_key)
        # Validate the decision projection before taking the usage row lock
        # for a Redis checkpoint. Healthy scans can settle throughout the read.
        a, b = await DecisionLedger(self._session).reconcile(org_id, period_start)
        raw, projects = await self._live_usage(usage_key)
        if any(key in raw for key in _ORIGINAL):
            await billing_repo.upsert_usage_counters(
                org_id=org_id,
                period_start=period_start,
                period_end=period_end,
                trace_count=int(raw["traces"]) if "traces" in raw else None,
                trace_eval_count=int(raw["trace_evals"]) if "trace_evals" in raw else None,
                session_eval_count=int(raw["session_evals"]) if "session_evals" in raw else None,
            )
            if projects:
                await billing_repo.save_project_counts(org_id, period_start, _project_fields(projects))
        if a or b or any(k in raw for k in DECISION_KEYS):
            # A cache eviction cannot erase a settlement or turn a transient failure into a charge.
            async with self._redis.pipeline(transaction=True) as pipeline:
                pipeline.hset(usage_key, mapping={"decision_trace_evals": a, "decision_session_evals": b})
                pipeline.expire(usage_key, self._compute_ttl(period_end))
                await pipeline.execute()

    async def invalidate_subscription_cache(self, org_id: UUID) -> None:
        """Remove the cached subscription so the next lookup fetches from DB."""
        cache_key = f"{SUB_CACHE_PREFIX}{org_id}"
        await self._redis.delete(cache_key)  # type: ignore[union-attr]

    async def delete_usage_key(self, org_id: UUID, period_start: datetime) -> None:
        """Remove the Redis usage hash for a given period."""
        usage_key = await self._period_key(org_id, period_start)
        await self._redis.delete(usage_key, f"{usage_key}:projects")  # type: ignore[union-attr]

    # -- Internal helpers -----------------------------------------------------

    async def _get_subscription_cached(self, org_id: UUID) -> _CachedSubscription | None:
        """Read through, upgrading entries written before period collisions were distinguished."""
        cache_key = f"{SUB_CACHE_PREFIX}{org_id}"
        cached = await self._redis.get(cache_key)
        if cached is not None:
            payload = json.loads(cached)
            if "additional_period" in payload:
                sub = _CachedSubscription(**payload)
                if not (
                    settings.local_development
                    and sub.plan == SubscriptionPlan.DEVELOPMENT
                    and sub.current_period_end <= datetime.now(timezone.utc)
                ):
                    return sub
        return await self.refresh_subscription_cache(org_id, only_if_absent=cached is None)

    async def refresh_subscription_cache(
        self, org_id: UUID, *, only_if_absent: bool = False
    ) -> _CachedSubscription | None:
        """Warm after a webhook. A concurrent cache miss cannot replace a newer webhook entry."""
        repo = BillingRepository(self._session)
        sub = await repo.get_subscription_by_org(org_id)
        cache_key = f"{SUB_CACHE_PREFIX}{org_id}"
        if sub is None:
            if not only_if_absent:
                await self._redis.delete(cache_key)
            return None
        cached = _CachedSubscription(
            **sub.model_dump(), additional_period=await repo.earlier_period_today(org_id, sub.current_period_start)
        )
        await self._redis.set(cache_key, cached.model_dump_json(), ex=SUB_CACHE_TTL, nx=only_if_absent)
        return cached

    async def _period_key(self, org_id: UUID, period_start: datetime) -> str:
        additional = await BillingRepository(self._session).earlier_period_today(org_id, period_start)
        return self._usage_key(org_id, period_start, additional=additional)

    @staticmethod
    def _usage_key(org_id: UUID, period_start: datetime, *, additional: bool = False) -> str:
        """Retain the existing key for the first period of each UTC day.

        A new subscription or downgrade on the same day must not inherit
        the old Redis counters or project breakdown.
        """
        utc = period_start.astimezone(timezone.utc)
        stamp = utc.strftime("%Y-%m-%d:%H%M%S%f" if additional else "%Y-%m-%d")
        return f"{USAGE_KEY_PREFIX}{org_id}:{stamp}"

    @staticmethod
    def _compute_ttl(period_end: datetime) -> int:
        """TTL for the usage hash: period duration + buffer."""
        remaining = (period_end - datetime.now(timezone.utc)).total_seconds()
        buffer = USAGE_KEY_BUFFER_DAYS * 86400
        return max(int(remaining) + buffer, buffer)
