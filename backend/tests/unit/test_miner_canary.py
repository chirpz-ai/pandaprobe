"""Matched input and admission checks for the network-free canary."""

import json
from copy import deepcopy

import pytest

from tests.miner_receipts import receipts
from app.core.evals.metrics.system_one.metric import AUTOMATIC_METRICS, RECIPES
from app.infrastructure.llm.decisions import DecisionError
from app.registry.settings import settings
from tests.benchmarks.canary import custom_panel, panel, observe, report, _unique


@pytest.fixture(scope="module")
def cases():
    return panel()


def test_pinned_variants_and_budgets(cases):
    frames, usage = cases
    assert len({f.key for f in frames}) == len(frames) == 47
    assert {r.metric_name for f in frames for r in f.bundle.recipes} == set(AUTOMATIC_METRICS)
    grouped = {f.case: f for f in frames if "/" not in f.case}
    assert len(grouped) == 14
    for f in frames:
        assert f.bundle.model == settings.EVAL_DECISION_MODEL
        assert set(f.bundle.model_dump()) == {"recipes", "extractor", "model"}
        assert f.body["model"] == "gemini-decision-2" and f.body["questions"].keys() == f.bundle.questions.keys()
        if "/" in f.case:
            shared = grouped[f.case.split("/")[0]]
            assert shared.source == f.source and f.body["input"] == shared.body["input"]
            assert len(f.bundle.recipes) == 1 and f.bundle.recipes[0] in shared.bundle.recipes
    assert usage["trace"]["projected"] == 500 and usage["session"]["projected"] == 100
    assert usage["trace"]["bundle_shapes"] == 5 and usage["session"]["bundle_shapes"] == 1
    for kind in ("trace", "session"):
        demand = usage[kind]["estimated_envelope"]
        assert not usage[kind]["omissions"]
        assert demand["maximum"] <= (4000 if kind == "trace" else 12000)
        assert sum(demand["histogram_lower_bound"].values()) == usage[kind]["projected"]


def test_custom_covers_all_slots_and_compares_like_for_like():
    frames, usage = custom_panel()
    assert len(frames) == len({f.key for f in frames}) == 34
    assert not usage["trace"]["omissions"] and not usage["session"]["omissions"]
    assert usage["trace"]["estimated_envelope"]["maximum"] <= 4000
    assert [len(f.bundle.questions) for f in frames if "/" not in f.case] == [35, 35, 9]
    cases = observe(frames, receipts(frames))
    assert all(v["passed"] and v["score"] == 1 for c in cases.values() for v in c["checks"].values())
    assert set(report(cases)["isolated_to_bundle"]) == set(RECIPES)


def test_isolated_and_bundled_drift_is_measured_on_the_same_cases(cases):
    frames, _ = cases
    raw = receipts(frames)
    baseline = observe(frames, raw)
    first = next(f for f in frames if f.case == "trace-0")
    changed = raw[first.key]
    for k in ("answer_relevancy_q0", "answer_relevancy_q1"):
        changed["answers"][k]["noul"] = 0
    changed["model_version"] = "candidate"
    report_data = report(observe(frames, raw), baseline)
    assert report_data["bundled_input_tokens"]["p95"] == 121
    assert report_data["total_cost_nano_usd"] == len(frames) * 121 * settings.MINER_INPUT_NANO_USD
    assert report_data["changed_provider_revision"] == 1 and report_data["changed_evidence"] == 0
    for axis in ("isolated_to_bundle", "baseline_to_candidate"):
        delta = report_data[axis]["answer_relevancy"]
        assert delta["new_flags"] == 1 and delta["removed_flags"] == 0
        assert delta["max_abs_delta"] == 0.75
    assert "actual_output" not in json.dumps(baseline)


def test_missing_or_incompatible_cases_do_not_silently_change_the_panel(cases, monkeypatch):
    frames, _ = cases
    raw = receipts(frames)
    baseline = observe(frames, raw)
    different = deepcopy(baseline)
    different["trace-0"]["source"] = "new"
    with pytest.raises(ValueError, match="Source panel changed"):
        report(baseline, different)
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        json.loads('{"answers":{},"answers":{}}', object_pairs_hook=_unique)
    with pytest.raises(ValueError, match="mismatched"):
        observe(frames, {})
    raw[frames[0].key]["answers"].clear()
    with pytest.raises(DecisionError):
        observe(frames, raw)
    monkeypatch.setattr(settings, "MINER_TRACE_TOKENS", 1)
    with pytest.raises(ValueError, match="assessable"):
        panel()
