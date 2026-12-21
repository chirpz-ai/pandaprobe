"""Operator-only cost and detection signals. No alert here controls admission."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from math import sqrt
from typing import Protocol

from app.core.miner.policy import Quality


class Statement(Protocol):
    """An operator-provided snapshot for the entire linked provider account."""

    as_of: datetime
    resets_at: datetime
    remaining_usd: float
    other_hourly_usd: float


def activity(rows: Iterable[Mapping]) -> list[dict]:
    """Summarize a rolling hour by scope, model and bundle from 5-minute windows.

    Alert on a three-window increase relative to the earlier 45 minutes.
    Unknown input is a lower bound on spend, never a known zero-cost call.
    """
    groups = {}
    fields = (
        "attempts",
        "settlements",
        "retries",
        "unknown_usage",
        "superseded",
        "transient_errors",
        "input_tokens",
        "estimated_tokens",
        "nano_usd",
        "unbilled_nano_usd",
    )
    for row in rows:
        key = (row["kind"], row["model"], row["bundle"], row["price_revision"])
        group = groups.setdefault(
            key,
            {
                "kind": key[0],
                "model": key[1],
                "bundle": key[2],
                "price_revision": key[3],
                **dict.fromkeys(fields, 0),
                "peak_5m_input_p95": None,
                "peak_5m_latency_p95": None,
                "samples": [(0, 0)] * 12,
            },
        )
        for name in fields:
            group[name] += int(row[name] or 0)
        for name in ("input_p95", "latency_p95"):
            if row[name] is not None:
                group["peak_5m_" + name] = max(group["peak_5m_" + name] or 0, float(row[name]))
        group["samples"][row["window"]] = (float(row["nano_usd"] or 0), row["settlements"])

    for group in groups.values():
        hourly = group["nano_usd"] / 1e9
        n = group["settlements"]
        count = group["attempts"]
        samples = group.pop("samples")
        baseline_n = sum(n for _, n in samples[3:])
        baseline = sum(cost for cost, _ in samples[3:]) / max(1, baseline_n)
        alerts = []
        if group["unknown_usage"]:
            alerts.append("missing_usage")
        if hourly and not n:
            alerts.append("spend_without_publications")
        if baseline_n >= 15 and baseline > 0 and all(k >= 5 and cost / k > 1.5 * baseline for cost, k in samples[:3]):
            alerts.append("sustained_unit_cost_increase")
        group.update(
            hourly_usd=hourly,
            daily_run_rate=hourly * 24,
            monthly_run_rate=hourly * 720,
            cost_per_publication=hourly / n if n else None,
            attempts_per_publication=count / n if n else None,
            unbilled_attempts=count - n,
            alerts=alerts,
        )
    return list(groups.values())


def account_forecast(snapshot: Statement | None, now: datetime, hourly_usd: float) -> dict:
    """Estimate time to exhaustion, given a fresh snapshot including non-Miner demand."""
    if snapshot is None:
        return dict(status="unreported")
    age = (now - snapshot.as_of).total_seconds() / 3600
    reset = (snapshot.resets_at - now).total_seconds() / 3600
    if not 0 <= age <= 24 or reset <= 0:
        return dict(status="stale", as_of=snapshot.as_of.isoformat())
    rate = hourly_usd + snapshot.other_hourly_usd
    remaining = max(0, snapshot.remaining_usd - rate * age)
    hours = remaining / rate if rate else None
    return dict(
        status="exhaustion_forecast" if remaining == 0 or (hours is not None and hours < reset) else "healthy",
        as_of=snapshot.as_of.isoformat(),
        hours_to_reset=round(reset, 2),
        hours_remaining=round(hours, 2) if hours is not None else None,
        linked_account_hourly_usd=rate,
        estimated_remaining_usd=remaining,
    )


# Closed groups only. Free-form source fields, provider text and user-supplied
# reviewer reasons never enter a monitoring dimension.
_LOSS_GROUPS = {
    "pending": (),
    "exclusion": ("administrative activity", "excluded by policy", "excluded tool", "tool sharing disabled"),
    "outside_policy": (
        "correction window closed",
        "session reopen limit",
        "admission closed",
        "history cancelled",
        "entitlement_revoked",
        "consent_required",
        "superseded",
        "awaiting budget",
    ),
    "ambiguous": (
        "ambiguous session identity",
        "ambiguous change in conversation",
        "unclear task boundary",
        "invalid span owner",
    ),
    "evidence": (
        "source unavailable",
        "incomplete conversation",
        "retrieval coverage incomplete",
        "reply redacted",
        "execution steps withheld",
        "tool name unavailable",
        "missing visible turn",
        "no visible replies",
        "incomplete evidence",
        "stalled task",
        "unfinished task",
    ),
    "inapplicable": ("all inapplicable", "no applicable checks"),
    "input_budget": ("input budget exceeded",),
    "capacity": (
        "project_rate",
        "organization_rate",
        "provider_rate",
        "bundle_circuit",
        "provider_circuit",
        "rate_limit",
    ),
    "dispatch": (
        "egress_disabled",
        "credentials_missing",
        "credentials_rejected",
        "provider_billing_unavailable",
        "meter_unavailable",
        "awaiting billing period",
        "period closed",
        "subscription_unavailable",
        "digest_key_missing",
        "pricing_missing",
        "unsupported_endpoint",
        "unsupported_model",
        "lease expired",
        "permit_in_use",
        "rate_control_unavailable",
        "dispatch_delayed",
    ),
    "provider": ("invalid_response", "timeout", "provider_unavailable", "safety_blocked", "provider_contract"),
    "settling": ("awaiting session inactivity",),
}
_LOSS = {reason: group for group, reasons in _LOSS_GROUPS.items() for reason in reasons}


def loss_group(reason: str) -> str:
    """Map a terminal or waiting reason to a low-cardinality operator dimension."""
    return _LOSS.get(reason, "evidence" if reason.startswith("missing ") else "other")


@dataclass
class _Sample:
    n: int = 0
    assessed: int = 0
    flagged: int = 0
    uncertain: int = 0
    queued: int = 0
    reasons: Counter = field(default_factory=Counter)
    versions: set = field(default_factory=set)
    policies: set = field(default_factory=set)
    truncated: bool = False

    def extend(self, hour: Mapping) -> None:
        for quality, n, assessed, _, _, queued in hour["stats"]:
            self.n += n
            self.assessed += assessed
            self.queued += queued
            if quality == Quality.FLAGGED:
                self.flagged += assessed
            elif quality == Quality.UNCERTAIN:
                self.uncertain += assessed
        self.policies.update(hour["policies"])
        self.versions.update(tuple(v[:4]) for v in hour["versions"])
        self.truncated |= len(hour["versions"]) > 64 or sum(hour["policies"].values()) != sum(
            s[1] for s in hour["stats"]
        )
        for key, value in hour["loss"].items():
            self.reasons[key if key in _LOSS_GROUPS else "other"] += value

    def report(self) -> dict:
        reasons = self.reasons.copy()
        other = self.n - self.assessed - reasons.total()
        if other > 0:
            reasons["unspecified"] = other
        return dict(
            captured=self.n,
            assessed=self.assessed,
            flagged=self.flagged,
            uncertain=self.uncertain,
            queued=self.queued,
            unassessed_by_reason=dict(reasons),
            coverage=self.assessed / self.n if self.n else None,
            flag_rate=self.flagged / self.assessed if self.assessed else None,
        )


def _increase(a: int, n: int, b: int, m: int, minimum: float) -> bool:
    """Use a size floor, an absolute effect floor and a three-standard-error screen."""
    if n < 100 or m < 300:
        return False
    pooled = (a + b) / (n + m)
    return (a * m - b * n) / (n * m) >= max(minimum, 3 * sqrt(pooled * (1 - pooled) * (1 / n + 1 / m)))


def detection(hours: Iterable[Mapping]) -> dict:
    """Compare a settled source hour with the preceding six hours for one project and kind.

    A missing rollup key means no captured sources. A dirty or reserved key means
    unknown, and must never contribute a zero to a comparison. Coverage loss is
    operationally important even during a scorer change. Only compare flag rates
    across identical observed scorer sets under a single policy.
    """
    recent, base = _Sample(), _Sample()
    dirty = 0
    for hour in hours:
        if not hour["ready"]:
            dirty += 1
            continue
        (recent if hour["recent"] else base).extend(hour)
    if dirty:
        return dict(incomplete_hours=dirty, alerts=["projection_incomplete"])
    comparable = (
        not (recent.truncated or base.truncated)
        and len(base.policies) == 1
        and base.policies == recent.policies
        and bool(recent.versions)
        and recent.versions == base.versions
    )
    alerts = []
    if _increase(recent.n - recent.assessed, recent.n, base.n - base.assessed, base.n, 0.15):
        alerts.append("coverage_loss")
    if comparable and _increase(recent.flagged, recent.assessed, base.flagged, base.assessed, 0.05):
        alerts.append("flag_rate_increase")
    return dict(recent=recent.report(), baseline=base.report(), comparable=comparable, alerts=alerts)
