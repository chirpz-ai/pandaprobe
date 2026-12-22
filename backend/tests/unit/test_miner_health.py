"""Synthetic cost telemetry and provider capacity. No live account reads."""

from datetime import UTC, datetime, timedelta

import pytest

from app.core.miner.health import account_forecast, activity, detection, loss_group
from app.registry.settings import ProviderStatement


def window(index, cost, count=5, unknown=0, bundle="task"):
    return dict(
        window=index,
        kind="trace",
        model="local-only",
        bundle=bundle,
        price_revision="a",
        attempts=count + 1,
        settlements=count,
        unknown_usage=unknown,
        retries=1,
        superseded=0,
        transient_errors=0,
        input_tokens=1000,
        estimated_tokens=1100,
        nano_usd=cost,
        unbilled_nano_usd=cost // 10,
        input_p95=125,
        latency_p95=320,
    )


def test_sustained_increase_requires_three_intervals_and_a_baseline():
    rows = [window(i, 100000 if i < 3 else 50000) for i in range(12)]
    (summary,) = activity(rows)
    assert summary["alerts"] == ["sustained_unit_cost_increase"]
    assert summary["unbilled_attempts"] == 12 and summary["attempts_per_publication"] == 1.2
    assert summary["cost_per_publication"] == pytest.approx(0.0000125)
    assert summary["daily_run_rate"] == pytest.approx(0.018)
    assert not activity(rows[1:])[0]["alerts"]
    assert not activity(rows[:5])[0]["alerts"]


def test_uncertain_usage_and_spend_with_no_settlements_are_explicit():
    first, second = activity([window(0, 120000, 0, 1), window(0, 50000, bundle="ok")])
    assert set(first["alerts"]) == {"missing_usage", "spend_without_publications"}
    assert first["cost_per_publication"] is None and first["attempts_per_publication"] is None
    assert first["unbilled_attempts"] == first["attempts"]
    assert not second["alerts"]


def test_external_account_headroom_includes_linked_traffic_and_expires():
    now = datetime.now(UTC)
    statement = ProviderStatement(
        as_of=now - timedelta(hours=1), resets_at=now + timedelta(hours=4), remaining_usd=90, other_hourly_usd=5
    )
    risk = account_forecast(statement, now, 25)
    assert risk["hours_remaining"] == 2 and risk["status"] == "exhaustion_forecast"
    assert account_forecast(statement, now, 1)["status"] == "healthy"
    assert account_forecast(statement, now + timedelta(days=1), 1)["status"] == "stale"
    assert account_forecast(None, now, 500)["status"] == "unreported"


def captured(*, recent=True, assessed=160, flagged=10, n=200, policy="v4", spec="pinned"):
    return dict(
        ready=True,
        recent=recent,
        stats=[
            ["passed", assessed - flagged, assessed - flagged, None, None, 0],
            ["flagged", flagged, flagged, None, None, 0],
            ["unavailable", n - assessed, 0, None, None, 0],
        ],
        policies={policy: n},
        versions=[[spec, "revision", "local", policy, assessed, None]] if assessed else [],
        loss={"evidence": n - assessed} if n > assessed else {},
    )


def test_coverage_and_detection_are_independent_and_use_assessed_denominators():
    previous = captured(recent=False, assessed=500, n=500, flagged=5)
    report = detection([previous, captured(flagged=32)])
    assert report["alerts"] == ["coverage_loss", "flag_rate_increase"]
    assert report["recent"]["coverage"] == 0.8
    assert report["recent"]["flag_rate"] == 0.2
    assert report["recent"]["unassessed_by_reason"] == {"evidence": 40}
    empty = detection([previous, captured(assessed=0, flagged=0)])
    assert empty["alerts"] == ["coverage_loss"] and empty["recent"]["flag_rate"] is None
    assert not detection([previous])["alerts"]


def test_rollout_unknown_and_small_samples_suppress_spurious_drift():
    previous = captured(recent=False, assessed=400, n=400, flagged=8)
    for current in [captured(policy="v5", flagged=40), captured(spec="new", flagged=40)]:
        result = detection([previous, current])
        assert not result["comparable"] and result["alerts"] == ["coverage_loss"]
    assert not detection([previous, captured(n=80, assessed=50, flagged=50)])["alerts"]
    assert not detection([captured(recent=False), captured(assessed=0, flagged=0)])["alerts"]
    # Exactly 5pp from a common event at modest volume is insufficient.
    assert not detection(
        [captured(recent=False, n=400, assessed=400, flagged=200), captured(n=200, assessed=200, flagged=110)]
    )["alerts"]
    result = detection([previous, captured(), dict(ready=False)])
    assert result == {"incomplete_hours": 1, "alerts": ["projection_incomplete"]}


def test_a_metric_revision_or_free_form_reason_cannot_leak_into_operator_dimensions():
    secret = "private value"
    row = captured(spec=secret)
    row["loss"] = {secret: 7, "exclusion": 3}
    recent = detection([row])
    assert secret not in str(recent) and loss_group(secret) == "other"
    assert recent["recent"]["unassessed_by_reason"] == {"unspecified": 30, "other": 7, "exclusion": 3}
    assert loss_group("missing actual_output") == "evidence"
    assert loss_group("project_rate") == "capacity"
    assert loss_group("provider_billing_unavailable") == "dispatch"
    assert loss_group("excluded tool") == "exclusion"


def test_issue_events_do_not_escape_rolled_back_transactions(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    from sqlalchemy.orm import Session

    from app.infrastructure.db.repositories import miner_telemetry_repo as telemetry

    events = []
    monkeypatch.setattr(telemetry, "logger", SimpleNamespace(info=lambda name, **data: events.append((name, data))))
    project = uuid4()
    with Session() as session:
        wrapper = SimpleNamespace(sync_session=session)
        session.begin()
        telemetry.issue_event(wrapper, project, action="recurring")
        session.rollback()
        with session.begin():
            telemetry.issue_event(wrapper, project, action="dismiss", reversal=True)
            assert not events
        with session.begin():
            pass
    assert events == [
        (
            "miner_issue_transition",
            dict(action="dismiss", project_ref=telemetry.project_ref(project), feedback_reversal=True),
        )
    ]
