"""Structural matching, low-volume intervals, identity and policy tests."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.core.miner.entities import identify
from app.core.miner.grouping import Signature, nearest, distance, position, anchor, interval


def signature(**kw):
    args = dict(
        workflow="booking",
        environment="prod",
        family="task_completion",
        failed=("task_completion",),
        assessed=("task_completion", "answer_relevancy"),
        path=("search", "reserve_hotel"),
        operation="reserve_hotel",
        error="invalid_argument",
        parameter="check_in",
        success_claim=True,
        score=0.1,
        retries=0,
    )
    return Signature(**{**args, **kw})


def test_distinct_failures_and_ambiguous_pairs():
    a = signature()
    repeated = signature(path=("search", "reserve_hotel", "reserve_hotel"), score=0.2, retries=1)
    assert repeated.exact == a.exact
    assert distance(a, repeated) < 0.19
    assert distance(a, signature(parameter="checkout")) is None
    assert distance(a, signature(parameter="")) is None
    assert distance(a, signature(error="")) is None
    assert (
        distance(
            signature(operation="operation", error="", parameter=""),
            signature(operation="operation", error="", parameter=""),
        )
        is None
    )
    assert distance(a, signature(operation="payment", error="timeout")) is None
    assert distance(a, signature(environment="other")) is None
    assert distance(a, signature(workflow="other")) is None
    assert distance(a, signature(family="answer_relevancy")) is None
    assert nearest(a, [(uuid4(), a), (uuid4(), signature(score=0.11))]) is None
    assert nearest(a, [(uuid4(), repeated)])
    assert not nearest(signature(operation="", error=""), [(uuid4(), signature(operation="", error=""))])


def test_layout_stability_and_prevalence():
    a = signature()
    point = position(5, "flagged", anchor(a.family, a.exact))
    assert all(0 < v < 65535 for v in point)
    assert point == position(5, "flagged", anchor(a.family, a.exact))
    assert interval(0, 0) is None
    low, high = interval(42, 1200)
    assert 0 < low < 0.035 < high < 0.06


def test_session_turn_identity_and_late_correction():
    now = datetime.now(UTC)
    a, b = uuid4(), uuid4()
    params = dict(
        project=uuid4(),
        secret="s" * 32,
        kind="session",
        source="s",
        intent="initial",
        turns=[str(a)],
        previous_turns=[a],
        last_scan_id="original",
        last_scan=now,
        now=now,
        reopens=0,
        corrections=0,
        max_reopens=3,
        max_corrections=1,
        window=300,
    )
    assert identify(**params).id == "original"
    assert identify(**{**params, "now": now + timedelta(minutes=8)}).reason
    assert identify(**{**params, "turns": [str(b)]}).reason
    assert identify(**{**params, "turns": [str(a), str(b)]}).reopened


def test_bounded_packing_keeps_new_issues_distinct_without_moving_an_old_one():
    from app.core.miner.grouping import CENTERS

    for family, (x, y) in CENTERS.items():
        centers = []
        for n in range(12):
            point = anchor(family, f"signature-{n}", centers)
            assert point == anchor(family, f"signature-{n}", reversed(centers))
            u, v = point
            assert ((u - x) / 8200) ** 2 + ((v - y) / 7600) ** 2 <= 1.001
            assert all((u - a) ** 2 + ((v - b) / 1.27) ** 2 > (4900 if n < 4 else 1900) ** 2 for a, b in centers)
            centers.append(point)
        assert centers[0] == anchor(family, "signature-0")


def test_synthetic_panel_keeps_prior_assignments_without_conflating_visible_errors():
    from tests.benchmarks.grouping import examples, replay, agreement

    cases = examples(1000, 1129)
    exact = replay(cases, structural=False)
    changing = replay(cases, structural=True, remember=False)
    matched = replay(cases, structural=True)
    assert matched["comparisons"]["max"] <= 32
    assert matched["pair_recall"] > exact["pair_recall"]
    assert changing["signature_changes"] > 0
    assert matched["signature_changes"] == matched["across_symptom_merges"] == 0
    # The fixture deliberately contains two indistinguishable root causes.
    assert matched["false_merges"] > 0 and matched["false_splits"] > 0
    a, b = uuid4(), uuid4()
    result = agreement(["a", "a", "b", "b"], [a, b, b, b])
    assert result["correct_pairs"] == 1 and result["false_merges"] == 2 and result["false_splits"] == 1
