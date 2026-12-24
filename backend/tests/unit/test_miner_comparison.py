"""Like-for-like release ages and direct standardization."""

from datetime import datetime, timedelta, UTC

import pytest

from app.core.miner.comparison import compare, shared_age, AgeWindow


def test_shared_window_uses_both_release_origins_and_active_filter():
    original = datetime.now(UTC)
    later = original + timedelta(hours=1)
    intervals = [(original, original + timedelta(hours=3)), (later, later + timedelta(days=5))]
    w = shared_age(intervals, original + timedelta(minutes=15), later + timedelta(hours=2))
    assert w.start == timedelta(minutes=15) and w.stop == timedelta(hours=2)
    assert w.bounds(later) == (later + timedelta(minutes=15), later + timedelta(hours=2))
    assert shared_age(intervals, later + timedelta(days=1), None) is None
    assert shared_age([(original, original), (later, later)], None, None) is None


def test_mix_shift_can_explain_raw_rate_increase():
    w = AgeWindow(timedelta(), timedelta(days=1))
    pairs = [("old", "en", "", 80, 8), ("old", "fr", "", 20, 10), ("new", "en", "", 20, 2), ("new", "fr", "", 80, 40)]
    result = compare("new", "old", w, pairs)
    assert result.recurrence == "observed"
    assert result.mix_shift and result.mix_distance == pytest.approx(0.6)
    assert result.status == "comparable" and result.current_rate == result.standardized_baseline_rate == 0.42
    assert result.excess_flags == 0 and result.dimensions == ("language",)
    changed = compare("new", "old", w, [*pairs, ("new", "de", "", 200, 0)])
    assert changed.recurrence == "awaiting_verification"
    assert changed.status == "insufficient_support" and changed.excess_flags is None
    empty = compare("new", "old", w, [])
    assert empty.status == "insufficient_support" and empty.mix_shift is None
    assert compare("new", "old", w, pairs * 65).status == "too_many_segments"


def test_recurrence_requires_comparable_traffic_and_never_auto_resolves():
    window = AgeWindow(timedelta(), timedelta(hours=1))
    for n, old, new, expected in [
        (7, 3, 0, "awaiting_verification"),
        (100, 3, 0, "none_observed"),
        (100, 0, 1, "new_signal"),
        (100, 2, 2, "observed"),
        (100, 0, 0, "unknown"),
    ]:
        value = compare("v2", "v1", window, [("v2", "", "", n, new), ("v1", "", "", n, old)])
        assert value.recurrence == expected
