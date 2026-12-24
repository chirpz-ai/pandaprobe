"""Traffic scenarios never change account balances or imply statistical certainty."""

from datetime import UTC, datetime, timedelta

from app.core.miner.entities import Estimate
from app.core.miner.forecast import Day, Traffic, forecast
from app.core.miner.policy import Policy

NOW = datetime(2026, 12, 10, tzinfo=UTC)


def simulate(days, *, policy=None, **options):
    draft = policy or Policy(uncapped=True)
    return forecast(
        Estimate(policy=draft, **options),
        Traffic(days=tuple(days)),
        now=NOW,
        start=NOW - timedelta(days=14),
        end=NOW + timedelta(days=14),
        organization_events=1140,
        committed=140,
        reserved=3,
    )


def test_observed_reopen_rate_and_reserved_allowance():
    counts = [Day(tasks=100, traces=90, sessions=10, reopens=5)] * 7
    result = simulate(counts)
    assert result["trace_scans"] == 1260 and result["session_scans"] == 210
    assert result["additional_events"] == 1470 and result["full_period_events"] == 2940
    assert result["recommended_cap"] == 3000
    assert result["sample_reopens"] == 35 and result["sample_eligible_sessions"] == 70
    assert result["baseline"] == 2143
    assert result["daily_volume_scenarios"] == [1470, 1470]
    assert simulate(counts, policy=Policy(cap=200))["additional_events"] == 57
    assert simulate(counts, policy=Policy(cap=100))["daily_volume_scenarios"] == [0, 0]


def test_empty_live_window_suggests_the_full_period_volume_for_enabled_scopes():
    empty = [Day()] * 7
    both = simulate(empty)
    assert both["example"] and both["recommended_cap"] == both["full_period_events"] == 10_000
    # Half the period remains. The cap suggestion still covers a full period.
    assert both["trace_scans"] == 4500 and both["session_scans"] == 500
    traces = simulate(empty, policy=Policy(cap=200, session_enabled=False))
    assert traces["recommended_cap"] == 9000 and traces["additional_events"] == 57
    sessions = Policy(uncapped=True, mode="custom", trace_enabled=False, metrics=("conversation_completeness",))
    assert simulate(empty, policy=sessions)["recommended_cap"] == 1000
    history = simulate(empty, origin="backfill", kind="trace", start=NOW - timedelta(days=7), end=NOW)
    assert history["recommended_cap"] == 100 and history["additional_events"] == 0


def test_empirical_daily_scenarios_are_separate_from_examples_and_history():
    data = [Day(tasks=100, traces=90, sessions=5)] + [Day()] * 6
    result = simulate(data)
    assert result["observed_days"] == 1 and result["daily_volume_scenarios"] == [0, 1330]
    empty = simulate([Day()] * 7, example_traces=1000, example_sessions=400)
    assert empty["example"] and empty["additional_events"] == 700
    assert empty["recommended_cap"] == 1400
    assert empty["daily_volume_scenarios"] is None and empty["sample_reopens"] is None
    history = simulate(data, origin="catch_up", kind="session", start=NOW - timedelta(days=7), end=NOW, event_limit=3)
    assert not history["example"] and history["additional_events"] == 3 and history["trace_scans"] == 0
    assert history["baseline"] == 2283


def test_partial_days_blend_matching_weekday_with_weekly_average():
    # Seven days ago the busiest day had all 70 eligible scans. Six hours
    # left today imply one quarter of the smoothed 40/day forecast.
    now = NOW + timedelta(hours=18)
    days = (Day(tasks=70, traces=70),) + (Day(),) * 6
    result = forecast(
        Estimate(policy=Policy(uncapped=True)),
        Traffic(days=days),
        now=now,
        start=NOW - timedelta(days=30),
        end=NOW + timedelta(days=1),
        organization_events=0,
        committed=0,
        reserved=0,
    )
    assert result["trace_scans"] == 10 and result["daily_volume_scenarios"] == [0, 18]


def test_estimate_reference_binds_terms_and_scope_without_changing_with_live_volume():
    from uuid import uuid4
    from app.core.miner.forecast import estimate_id
    from app.registry.constants import SubscriptionPlan

    project = uuid4()
    policy = Policy(cap=100, trust_session_close=False)
    price = {"included_events": 100000, "unit_price": "0.004"}
    args = dict(project=project, policy=policy, plan=SubscriptionPlan.STARTUP, pricing=price, period_end=NOW)
    original = estimate_id(**args)
    assert len(original) == 64
    assert original == estimate_id(**args, history=Estimate(policy=policy, example_traces=100))
    for changes in (
        {"project": uuid4()},
        {"plan": SubscriptionPlan.ENTERPRISE},
        {"period_end": NOW + timedelta(seconds=1)},
        {"policy": Policy(uncapped=True)},
        {"policy": Policy(cap=100, trust_session_close=True)},
        {"pricing": {**price, "unit_price": "0.01"}},
        {"pricing": {**price, "included_events": 90000}},
    ):
        assert estimate_id(**{**args, **changes}) != original
    history = Estimate(
        policy=policy, start=NOW - timedelta(days=2), end=NOW, origin="backfill", kind="trace", event_limit=30
    )
    approved = estimate_id(**args, history=history)
    assert approved != original
    for change in (
        {"start": NOW - timedelta(days=1)},
        {"end": NOW - timedelta(hours=1)},
        {"kind": "session"},
        {"origin": "catch_up"},
        {"fresh": True},
        {"event_limit": 31},
    ):
        assert estimate_id(**args, history=history.model_copy(update=change)) != approved


def test_explicit_consent_and_sharing_switches_require_booleans():
    import pytest
    from app.core.miner.policy import Consent, consent_current
    from app.registry.constants import SubscriptionPlan

    values = dict(policy_version="miner-v1", price_version="pooled-events-v1", allow_egress=True, accept_overage=True)
    plan = SubscriptionPlan.STARTUP
    pricing = {"unit_price": "0.004"}
    stored = dict(**values, plan=plan.value, pricing=pricing)
    assert consent_current(stored, plan, pricing)
    for key in values:
        assert not consent_current({**stored, key: None}, plan, pricing)
        assert not consent_current({**stored, key: 1}, plan, pricing)
        with pytest.raises(ValueError):
            Consent(**{**values, key: 1})
    for key in ("share_retrieval", "share_tools", "trust_session_close", "session_enabled", "trace_enabled"):
        with pytest.raises(ValueError):
            Policy(cap=20, **{key: "true"})
    with pytest.raises(ValueError):
        Policy(uncapped=1)
