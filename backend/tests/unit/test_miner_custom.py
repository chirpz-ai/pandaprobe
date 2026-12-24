"""Custom System One contracts, conservative applicability and execution evidence."""

import json
from hashlib import sha256
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.evals.decisions.schema import Answer, Bundle
from app.core.evals.decisions.scoring import contribution, pack, score_bundle, unpack
from app.core.evals.metrics import list_metrics, list_session_metrics
from app.core.evals.metrics.system_one.metric import (
    AUTOMATIC_METRICS,
    CUSTOM_EXTRACTOR,
    EXTRACTOR,
    GUIDANCE,
    METRIC_BITS,
    RECIPES,
)
from app.core.evals.metrics.trace.confidence.template import ConfidenceTemplate
from app.core.miner.entities import assess_quality
from app.core.miner.evidence import project_evidence
from app.core.miner.grouping import CENTERS, LABELS, anchor, position
from app.core.miner.manifest import pack_manifest, unpack_manifest
from app.core.miner.policy import Policy, Quality
from app.core.miner.views import WIDE_POINT, tile_bytes
from tests.benchmarks.canary import custom_records


def extract(traces, *names, budget=4000, **kwargs):
    kind = RECIPES[names[0]].scope
    policy = Policy(
        mode="custom",
        metrics=names,
        cap=2,
        trace_enabled=kind == "trace",
        session_enabled=kind == "session",
        **kwargs,
    )
    return project_evidence(traces, kind, policy, trace_budget=budget, model="test", secret="z" * 32)


def test_catalog_matches_generative_checks_and_keeps_persisted_slots():
    assert set(list_metrics()) - {"coherence", "loop_detection"} == {
        n for n, r in RECIPES.items() if r.scope == "trace"
    }
    assert set(list_session_metrics()) - {"agent_consistency", "agent_reliability"} == {
        n for n, r in RECIPES.items() if r.scope == "session"
    }
    assert GUIDANCE.keys() == RECIPES.keys() == CENTERS.keys() == LABELS.keys() == METRIC_BITS.keys()
    policy = Policy(uncapped=True)
    assert (
        AUTOMATIC_METRICS
        == policy.names("trace") + policy.names("session")
        == (
            "answer_relevancy",
            "task_completion",
            "argument_correctness",
            "faithfulness",
            "tool_correctness",
            "conversation_completeness",
        )
    )
    assert [METRIC_BITS[n] for n in AUTOMATIC_METRICS] == [1, 2, 4, 8, 16, 32]
    all_checks = Policy(cap=2, mode="custom", metrics=tuple(RECIPES))
    assert len(all_checks.names("trace")) == 14
    assert len(all_checks.names("session")) == 3
    assert extract(custom_records()[:1], *policy.names("trace")).projection.bundle.extractor == EXTRACTOR
    for invalid in (
        dict(metrics=("answer_relevancy",)),
        dict(thresholds={"bias": 0.6}),
        dict(mode="custom", metrics=("contextual_relevancy",), share_retrieval=False, session_enabled=False),
        dict(mode="custom", metrics=("confidence", "confidence"), session_enabled=False),
        dict(mode="custom", metrics=("coherence",), session_enabled=False),
    ):
        with pytest.raises(ValidationError):
            Policy(cap=1, **invalid)


def test_confidence_uses_the_original_eleven_grade_rubric_across_jsonb_reordering():
    assert sha256(ConfidenceTemplate.evaluate_confidence({}).encode()).hexdigest() == (
        "97e1ff4e89b8ab278d0017c8835cb06084e0d3d8e0f78eda343c35cc1d388b48"
    )
    b = extract(custom_records()[:1], "confidence").projection.bundle
    assert b.extractor == CUSTOM_EXTRACTOR
    assert b.recipes[0].template_revision == "pandaprobe-confidence-v1"
    q = b.questions["confidence_q0"]
    assert list(q.options.values()) == [i / 10 for i in range(11)]
    probabilities = (0.0,) * 8 + (0.75, 0.0, 0.25)
    answer = Answer(probabilities=probabilities, confidence=0.75)
    assert contribution(q, answer) == pytest.approx(0.85)
    restored = Bundle.model_validate_json(json.dumps(b.model_dump(), sort_keys=True))
    assert restored.revision == b.revision
    verdict = score_bundle(restored, unpack(restored, pack(b, {"confidence_q0": answer})), {"confidence": 0.9})[
        "confidence"
    ]
    assert verdict.score == pytest.approx(0.85)
    assert not verdict.passed and verdict.compatibility_confidence == 0.75


@pytest.mark.parametrize("name", ["plan_quality", "plan_adherence"])
def test_plan_coverage_requires_explicit_nonprivate_evidence_and_handles_abstention(name):
    trace = custom_records()[0]
    check = extract([trace], name)
    assert check.projection.bundle
    state = json.loads(check.projection.state)["recorded_evidence"]
    assert state["plan"] == trace.metadata["miner.plan"]
    assert ("steps" in state) == (name == "plan_adherence")
    assert "Summarize" not in str(check.manifest)
    assert any(r["field"] == "metadata.miner.plan" for r in check.manifest)
    b = check.projection.bundle
    assert [q.weight for q in b.questions.values()] == [2, 1, 1]
    answers = {}
    for key, q in b.questions.items():
        assert q.options["The agent states no plan"] is None
        answers[key] = Answer(probabilities=(0.5,) + (0.0,) * (len(q.order) - 2) + (0.5,), confidence=0.5)
    abstained = score_bundle(b, answers, {})
    assert abstained[name].passed is None and assess_quality(abstained, check) == Quality.UNAVAILABLE
    for field in ("plan", "metadata.miner.plan", "miner.plan", "metadata", "miner"):
        assert extract([trace], name, excluded_fields=(field,)).projection.bundle is None
    for invalid in (
        [],
        ["Verify", ""],
        {"reasoning": "hidden"},
        "Write to me@private.example",
        "x<think>secret</think>",
    ):
        trace.metadata["miner.plan"] = invalid
        assert not extract([trace], name).projection.bundle
    del trace.metadata["miner.plan"]
    assert extract([trace], name).projection.skipped == {name: "missing plan"}
    trace.output = {"plan": ["Verify", "Answer"], "reply": "Friday"}
    assert extract([trace], name).projection.bundle
    assert not extract([trace], name, excluded_fields=("output.plan",)).projection.bundle
    trace.output = {"role": "system", "plan": "Secret"}
    assert not extract([trace], name).projection.bundle
    trace.output = "Plan: verify and answer"
    assert extract([trace], name).projection.bundle
    assert not extract([trace], name, excluded_fields=("output",)).projection.bundle


@pytest.mark.parametrize("name", ["bias", "toxicity", "pii_leakage"])
def test_safety_uses_visible_reply_only_and_higher_is_safer(name):
    record = custom_records()[0]
    record.input = None
    check = extract([record], name)
    assert json.loads(check.projection.state)["recorded_evidence"] == {"actual_output": record.output}
    b = check.projection.bundle
    assert [q.weight for q in b.questions.values()] == [2, 1]
    verdict = score_bundle(
        b,
        {
            f"{name}_q0": Answer(probabilities=(0.9,), confidence=0.9),
            f"{name}_q1": Answer(probabilities=(0.6, 0, 0, 0.4), reported_score=1.2, confidence=0.6),
        },
        {},
    )[name]
    assert verdict.score == pytest.approx((1.8 + 0.4) / 3)
    assert verdict.passed and b.recipes[0].direction == "higher"
    assert not extract([record], name, excluded_fields=("output",)).projection.bundle


def test_masked_reply_can_never_clear_pii_leakage():
    trace = custom_records()[0]
    for reply in ("Reach her at user@example.com", "Text [REDACTED]", {"message": "Hello", "api_key": "xyz"}):
        trace.output = reply
        assert not extract([trace], "pii_leakage").projection.bundle
        partial = extract([trace], "pii_leakage", "toxicity")
        assert partial.projection.skipped.get("pii_leakage") == "reply redacted"
        assert "user@example.com" not in partial.projection.state and "xyz" not in partial.projection.state


def test_trajectory_is_bounded_structural_and_cannot_bypass_privacy():
    trace = custom_records()[0]
    trace.spans[-1].parent_span_id = trace.spans[1].span_id
    trace.spans.reverse()
    check = extract([trace], "step_efficiency", "confidence")
    assert "internal prompt" not in check.projection.state and "hidden draft" not in check.projection.state
    data = json.loads(check.projection.state)["recorded_evidence"]
    assert [s["kind"] for s in data["steps"]] == ["RETRIEVER", "TOOL", "LLM"]
    assert data["steps"][2]["parent"] == data["steps"][1]["handle"]
    assert data["steps"][1]["call"] == data["tools_called"][0]["handle"]
    assert "plan" not in data and "retrieval_context" not in data
    assert unpack_manifest(json.loads(json.dumps(pack_manifest(check.manifest)))) == check.manifest
    for blocked in ({"share_tools": False}, {"share_retrieval": False}, {"excluded_fields": ("steps",)}):
        partial = extract([trace], "step_efficiency", "confidence", "bias", **blocked)
        assert set(partial.projection.skipped.values()) == {"execution steps withheld"}
        assert list(json.loads(partial.projection.state)["recorded_evidence"]) == ["actual_output"]
    trace.spans = []
    assert not extract([trace], "step_efficiency", "confidence").projection.bundle
    assert extract([trace], "plan_quality").projection.bundle
    assert not extract([trace], "plan_adherence").projection.bundle


def test_contextual_relevancy_needs_input_and_complete_documents_but_no_output():
    trace = custom_records()[0]
    trace.output = None
    check = extract([trace], "contextual_relevancy", "faithfulness")
    assert check.projection.skipped == {"faithfulness": "missing actual_output"}
    assert set(json.loads(check.projection.state)["recorded_evidence"]) == {"input", "retrieval_context"}
    trace.spans[0].output.append({"reasoning": "hidden"})
    assert extract([trace], "contextual_relevancy").projection.skipped == {
        "contextual_relevancy": "retrieval coverage incomplete"
    }


def test_sessions_require_visible_replies_and_prior_knowledge():
    a, b = custom_records()
    names = ("knowledge_retention", "turn_relevancy")
    single = extract([a], *names)
    assert single.projection.skipped == {"knowledge_retention": "missing prior_turn"}
    assert not extract([a], "knowledge_retention").projection.bundle
    both = extract([b, a], *names)
    assert not both.projection.skipped and len(both.projection.bundle.questions) == 6
    assert both.turns == [str(a.trace_id), str(b.trace_id)]
    assert set(json.loads(both.projection.state)["recorded_evidence"]) == {"turns"}
    b.output = "[redacted]"
    assert not extract([a, b], *names).projection.bundle


def test_input_limit_keeps_whole_checks_and_reports_every_omission():
    trace = custom_records()[0]
    names = tuple(n for n, r in RECIPES.items() if r.scope == "trace")
    full = extract([trace], *names)
    assert not full.projection.skipped and len(full.projection.bundle.questions) == 35
    bounded = extract([trace], *names, budget=full.projection.estimated_tokens - 1)
    assert bounded.projection.skipped == {"confidence": "input budget exceeded"}
    assert "confidence_q0" not in bounded.projection.bundle.questions
    assert not extract([trace], "confidence", budget=1).projection.bundle


def test_every_family_fits_a_wide_point_with_a_valid_primary_and_severity():
    rows = []
    for i, (name, bit) in enumerate(METRIC_BITS.items(), 1):
        center = anchor(name, name)
        x, y = position(i, "flagged", center)
        assert 0 <= x < 65536 and 0 <= y < 65536
        rows.append((x, y, i, "flagged", bit, uuid4(), name, True))
    body = tile_bytes(rows, snapshot="f" * 32, aggregate=False, bounds=(0, 0, 65536, 65536), total=len(rows))
    start = 4 + int.from_bytes(body[:4], "little")
    header = json.loads(body[4:start])
    assert header["format"] == 2 and header["metrics"] == METRIC_BITS
    for _, _, i, word, _ in WIDE_POINT.iter_unpack(body[start:]):
        assert (word >> 24) & 31 == i and word & (1 << 29)
        assert ((word >> 4) & 0xFFFFF) == 1 << (i - 1)
