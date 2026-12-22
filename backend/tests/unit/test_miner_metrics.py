"""Synthetic parity, coverage, eligibility and egress tests."""

from datetime import datetime, UTC, timedelta
from uuid import uuid4

import pytest

from app.core.evals.decisions.calibration import Calibration, evaluate_labels
from app.core.evals.decisions.schema import Answer, Bundle, Choice, Recipe
from app.core.evals.decisions.scoring import contribution, score_bundle
from app.core.evals.metrics.system_one.metric import RECIPES, tool_match
from app.core.miner.evidence import project_evidence
from app.core.miner.policy import Policy, State, transition, entitled
from app.core.traces.entities import Trace, Span
from app.registry.constants import SubscriptionPlan, SubscriptionStatus, SpanStatusCode
from app.registry.exceptions import ConflictError


def booking(**overrides):
    fields = dict(
        trace_id=uuid4(),
        project_id=uuid4(),
        started_at=datetime.now(UTC),
        input="Book a hotel",
        output="Confirmed",
        status="COMPLETED",
        name="booking",
    )
    fields.update(overrides)
    return Trace(**fields)


def project(*traces, kind="trace", policy=None, **kwargs):
    return project_evidence(
        list(traces),
        kind,
        policy or Policy(cap=200),
        secret="s" * 32,
        model="gemini/gemini-decision-2",
        **kwargs,
    )


@pytest.mark.parametrize(
    "name",
    [
        "answer_relevancy",
        "task_completion",
        "argument_correctness",
        "faithfulness",
        "conversation_completeness",
        "contextual_relevancy",
        "summarization",
        "knowledge_retention",
        "turn_relevancy",
    ],
)
def test_pinned_jev_reference_recipe(name):
    recipe = RECIPES[name]
    assert [q.weight for q in recipe.questions] == [2, 1, 1]
    assert len(recipe.questions[2].levels) == 4
    bundle = Bundle(recipes=(recipe,), extractor="v1", model="test")
    answers = {
        f"{name}_q0": Answer(probabilities=(0.15,), confidence=0.85),
        f"{name}_q1": Answer(probabilities=(0.1,), confidence=0.9),
        f"{name}_q2": Answer(probabilities=(0.45, 0.25, 0.10, 0.2), confidence=0.6, reported_score=1.05),
    }
    result = score_bundle(bundle, answers, {})[name]
    assert result.score == pytest.approx(0.1875)
    assert result.passed is False and result.compatibility_confidence == 0.6
    assert score_bundle(bundle, answers, {name: 0.1})[name].passed


def test_no_credit_for_empty_aggregate_and_choice_renormalization():
    q = Choice(instructions="test", options={"pass": 1, "partial": 0.25, "na": None})
    assert contribution(q, Answer(probabilities=(0.4, 0.2, 0.4), confidence=0.4)) == pytest.approx(0.75)
    recipe = Recipe(metric_name="example", template_revision="1", scope="trace", requires=(), questions=(q,))
    result = score_bundle(
        Bundle(recipes=(recipe,), model="test", extractor="a"),
        {"example_q0": Answer(probabilities=(0.5, 0, 0.5), confidence=0.5)},
        {},
    )["example"]
    assert result.passed is None and result.score is None


def test_tool_correctness_and_structural_evidence():
    trace = booking(
        metadata={
            "miner.expected_tools": ["reserve", "reserve"],
            "miner.available_tools": {"reserve": "Reserve inventory"},
        }
    )
    trace.spans = [
        Span(
            span_id=uuid4(),
            trace_id=trace.trace_id,
            name="reserve",
            kind="TOOL",
            started_at=trace.started_at,
            input={"date": "Monday", "api_key": "secret"},
            output={"error": "Inventory rejected", "status": 200},
        ),
        Span(
            span_id=uuid4(),
            trace_id=trace.trace_id,
            name="docs",
            kind="RETRIEVER",
            started_at=trace.started_at,
            output={"documents": [{"text": "Sold out"}]},
        ),
    ]
    evidence = project(trace)
    assert evidence.projection.tool_match == 0.5
    assert "secret" not in evidence.projection.state
    assert len(evidence.projection.bundle.recipes) == 5
    assert len(evidence.projection.bundle.questions) == 13
    assert evidence.diagnostics[0]["success_claim"]
    assert evidence.diagnostics[0]["category"] == "inventory_rejected"
    assert "Confirmed" not in str(evidence.manifest)
    trace.spans.append(
        trace.spans[0].model_copy(
            update={
                "span_id": uuid4(),
                "started_at": trace.started_at + timedelta(seconds=2),
                "status": SpanStatusCode.OK,
                "output": {"success": True},
            }
        )
    )
    assert not project(trace).diagnostics
    assert project(trace).projection.tool_match == 1
    assert project(trace, policy=Policy(cap=1, excluded_tools=("reserve",))).reason == "excluded tool"


def test_visible_evidence_guards_and_canonicalization():
    trace = booking(
        input={"messages": [{"role": "user", "content": "old"}, {"role": "user", "content": "new"}]},
        output={
            "messages": [
                {
                    "role": "assistant",
                    "content": [{"type": "reasoning", "text": "private"}, {"type": "text", "text": "hello me@x.org"}],
                }
            ]
        },
    )
    first = project(trace)
    state = first.projection.state
    assert (
        "new" in state
        and "hello" in state
        and "old" not in state
        and "private" not in state
        and "me@x.org" not in state
    )
    trace.release = "2.0"
    trace.tags = ["test"]
    assert first.inference_digest("s" * 32, trace.project_id) == project(trace).inference_digest(
        "s" * 32, trace.project_id
    )
    assert first.inference_digest("s" * 32, trace.project_id) != first.inference_digest("s" * 32, uuid4())
    trace.output = "Which day?"
    assert "task_completion" in project(trace).projection.skipped
    assert project(trace, trace_budget=2).projection.bundle is None
    assert project(trace, oversized=True).projection.bundle is None
    trace.tags = ["pandaprobe:private"]
    assert project(trace).projection.bundle is None


def test_conversation_boundary_and_identity():
    a = booking(session_id="s", user_id="alice")
    b = booking(
        session_id="s",
        user_id="alice",
        project_id=a.project_id,
        input="second",
        started_at=a.started_at + timedelta(minutes=1),
    )
    b.release = "v2"
    b.name = "confirm"
    session = project(b, a, kind="session")
    assert session.turns == [str(a.trace_id), str(b.trace_id)]
    assert session.endpoint.release == "v2" and session.endpoint.workflow == "confirm"
    assert session.endpoint.started_at == b.started_at
    b.user_id = "other"
    assert "ambiguous" in project(a, b, kind="session").reason
    b.user_id = a.user_id
    b.status = "RUNNING"
    assert project(a, b, kind="session").projection.bundle is None


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"cap": 1, "uncapped": True},
        {"cap": 1, "mode": "custom", "metrics": ["coherence"]},
        {"cap": 1, "requests_per_minute": 1_000_001},
        {"cap": 1, "requests_per_minute": True},
    ],
)
def test_policy_rejects_unsafe_choices(args):
    with pytest.raises(ValueError):
        Policy(**args)


def test_project_control():
    assert transition(State.RUNNING, "pause", 1) == (State.DRAINING, State.PAUSED)
    assert transition(State.PAUSED, "resume", 0) == (State.RUNNING, None)
    with pytest.raises(ConflictError):
        transition(State.PAUSED, "start", 0)
    for plan in SubscriptionPlan:
        assert entitled(plan, SubscriptionStatus.ACTIVE, local=False) == (
            plan in (SubscriptionPlan.STARTUP, SubscriptionPlan.ENTERPRISE)
        )
        assert not entitled(plan, SubscriptionStatus.CANCELED, local=True)
    assert entitled(SubscriptionPlan.DEVELOPMENT, SubscriptionStatus.ACTIVE, local=True)


def test_candidate_curve_requires_independent_effective_support_per_bin():
    from app.core.evals.decisions.calibration import fit_curve

    kwargs = dict(
        upper_bounds=(0.4, 1),
        minimum_clusters=2,
        revision="dry-run",
        bundle_revision="frozen",
        metric_name="task_completion",
    )
    fit = [("a", 0.1, True, 1), ("b", 0.4, False, 1), ("c", 0.8, False, 1), ("d", 0.9, False, 1)]
    curve = fit_curve(fit, **kwargs)
    assert curve.failure_rates == (0.5, 0)
    assert curve.risk("task_completion", "frozen", 0.4) == 0.5
    assert curve.risk("task_completion", "different", 0.4) is None
    with pytest.raises(ValueError, match="independent"):
        fit_curve([*fit[:-1], ("c", 0.9, True, 1)], **kwargs)
    with pytest.raises(ValueError, match="independent"):
        fit_curve([*fit[:-1], ("d", 0.9, True, 900)], **kwargs)


def test_calibration_only_for_reviewed_cohort():
    curve = Calibration(
        revision="1", metric_name="test", bundle_revision="a", upper_bounds=(0.5, 1), failure_rates=(0.98, 0.1)
    )
    assert curve.risk("test", "b", 0.2) is None and curve.risk("test", "a", 0.2) == 0.98
    assert evaluate_labels([(0.9, True, 1), (None, True, 1), (0.1, False, 2)], 0.75) == pytest.approx(
        dict(precision=1, recall=0.5, coverage=0.75, brier=0.01, flags=1)
    )


def test_credentials_and_nonvisible_roles_never_enter_projection():
    trace = booking(
        input=[{"role": "system", "content": "hidden instructions"}, {"role": "user", "content": "find a hotel"}],
        output={"role": "assistant", "content": "<analysis>hidden analysis</analysis>Okay"},
    )
    trace.spans = [
        Span(
            span_id=uuid4(),
            trace_id=trace.trace_id,
            name="search",
            kind="TOOL",
            started_at=trace.started_at,
            input={
                "accessToken": "hidden access",
                "clientSecret": "hidden client",
                "apiKey": "hidden key",
                "requestHeaders": {"X-Token": "hidden headers"},
                "result": {"type": "reasoning", "text": "hidden chain"},
                "params": [{"name": "password", "value": "hidden password"}],
                "encoded": '{"privateKey":"hidden key"}',
            },
            output={"city": "Berlin"},
        )
    ]
    data = project(trace)
    assert "hidden" not in data.projection.state
    assert "Berlin" in data.projection.state
    assert any(
        ref.get("span_id") and ref["field"] == "input" and ref["availability"] == "redacted" for ref in data.manifest
    )
    trace.output = {"role": "tool", "content": "hidden output"}
    assert "hidden" not in project(trace).projection.state


def test_session_digest_binds_members_even_for_exact_text_duplicates():
    trace = booking(session_id="s")
    other = trace.model_copy(update={"trace_id": uuid4()})
    assert project(trace, kind="session").inference_digest("s" * 32, trace.project_id) != project(
        other, kind="session"
    ).inference_digest("s" * 32, trace.project_id)


def test_customer_exclusions_also_cover_nested_text_and_unselected_tool_definitions():
    trace = booking(
        metadata={
            "miner.available_tools": {"payments": "restricted description", "reserve": "booking"},
            "miner.expected_tools": ["reserve"],
        }
    )
    trace.spans = [
        Span(
            span_id=uuid4(),
            trace_id=trace.trace_id,
            name="reserve",
            kind="TOOL",
            started_at=trace.started_at,
            status="OK",
            input={
                "safe": "Oslo",
                "records": [{"billingReference": "restricted identifier"}],
                "string": '{"Billing_reference":"restricted number"}',
                "params": [{"key": "billing.reference", "value": "restricted field"}],
            },
            output={"code": "inventory_rejected", "billing_reference": "restricted output"},
        )
    ]
    policy = Policy(cap=2, excluded_fields=("billing_reference",), excluded_tools=("payments",))
    ev = project(trace, policy=policy)
    assert ev.projection.bundle and "Oslo" in ev.projection.state
    assert "restricted" not in ev.projection.state
    assert ev.diagnostics[0]["success_claim"] and ev.diagnostics[0]["category"] == "inventory_rejected"
    assert "tool_correctness" in ev.projection.skipped
    trace.input = {"messages": [{"role": "user", "content": "restricted request"}]}
    ev = project(trace, policy=Policy(cap=2, excluded_fields=("content",), excluded_tools=("payments",)))
    assert not ev.projection.bundle and "restricted" not in ev.projection.state


def test_matching_preserves_function_versions_and_selection_alone_is_not_billable():
    from app.core.evals.decisions.schema import Noul
    from app.core.miner.entities import assess_quality, Quality

    trace = booking(metadata={"miner.available_tools": {"BookV1": "Reserve", "BookV2": "Change"}})
    trace.spans = [
        Span(
            trace_id=trace.trace_id,
            span_id=uuid4(),
            kind="TOOL",
            name="BookV1",
            started_at=trace.started_at,
            input={"day": "Monday"},
            output={"ok": True},
        )
    ]
    only = Policy(mode="custom", cap=2, metrics=("tool_correctness",), session_enabled=False)
    assert project(trace, policy=only).projection.bundle is None
    observed = project(trace, trace_budget=12000)
    b = observed.projection.bundle
    assert observed.projection.tool_match is None
    assert '"name":"BookV1"' in observed.projection.state
    answers = {
        k: Answer(probabilities=(1.0,), confidence=1.0)
        if isinstance(q, Noul)
        else Answer(
            probabilities=tuple(
                float(i == (0 if k.startswith("tool_") else len(q.levels) - 1)) for i in range(len(q.levels))
            ),
            confidence=1,
            reported_score=0 if k.startswith("tool_") else len(q.levels) - 1,
        )
        for k, q in b.questions.items()
    }
    verdicts = score_bundle(b, answers, {})
    selection = verdicts["tool_correctness"]
    assert (
        selection.score is selection.passed is None and selection.contributions == (0.0,) and selection.diagnostic_only
    )
    assert assess_quality(verdicts, observed) == Quality.PASSED
    trace.metadata["miner.expected_tools"] = ["BookV2"]
    full = project(trace, trace_budget=12000)
    assert full.projection.tool_match == 0 and full.projection.bundle.revision != b.revision
    verdict = score_bundle(full.projection.bundle, answers, {}, tool_match=full.projection.tool_match)[
        "tool_correctness"
    ]
    assert verdict.score == 0 and not verdict.passed and not verdict.diagnostic_only
    assert project(trace, policy=only).projection.bundle


def test_unclear_boundary_cannot_hide_behind_a_relevant_reply():
    from app.core.evals.decisions.schema import MetricVerdict
    from app.core.miner.entities import assess_quality, Quality

    trace = booking(output="Still processing. Would you like to wait?")
    evidence = project(trace)
    verdict = MetricVerdict(score=1, threshold=0.5, passed=True, compatibility_confidence=1, contributions=(1, 1, 1))
    assert "task_completion" in evidence.projection.skipped
    assert assess_quality({"answer_relevancy": verdict}, evidence) == Quality.UNCERTAIN
    trace.metadata["miner.terminal"] = True
    assert "task_completion" not in project(trace).projection.skipped


@pytest.mark.parametrize("excluded", [True, "true", "TRUE", "1", 1, None, {}, []])
def test_exclude_is_fail_closed_for_all_session_turns(excluded):
    visible = booking(session_id="t")
    private = booking(
        session_id="t", project_id=visible.project_id, metadata={"miner.exclude": excluded}, input="private"
    )
    ev = project(visible, private, kind="session")
    assert ev.projection.bundle is None and ev.reason == "excluded by policy"
    assert ev.projection.state == ""


def test_session_close_is_opt_in_typed_and_attached_to_last_task():
    trusted = Policy(cap=100, trust_session_close=True)
    trace = booking(session_id="t", metadata={"miner.session_closed": True})
    assert project(trace, kind="session").closure == "inferred"
    assert project(trace, kind="session", policy=trusted).closure == "explicit"
    next_turn = booking(session_id="t", project_id=trace.project_id, metadata={"miner.session_closed": "true"})
    assert project(next_turn, trace, kind="session", policy=trusted).closure == "inferred"


@pytest.mark.parametrize(
    "embedded",
    [
        "Authorization: Bearer restricted_auth",
        "proxy-authorization: Basic restricted_basic==",
        "Cookie: booking=123; identity=restricted_session",
        "Set-Cookie: booked=1; Path=/; token=restricted_cookie",
        "password='restricted pass phrase'",
        'client_secret="restricted value"',
        "postgresql://service:restricted_password@localhost/orders",
        "https://files.example/download?X-Amz-Signature=restricted_sig",
        "https://example.org/oauth#code=restricted_code",
        "github_pat_restricted_1234567890",
        "xoxb-restricted-slack-1234567890",
        "-----BEGIN OPENSSH PRIVATE KEY-----\nrestricted_key\n-----END OPENSSH PRIVATE KEY-----",
        "<analysis class='work'>restricted_state</analysis>",
        "<scratchpad>restricted_notes</scratchpad>",
        "<think>restricted_streaming",
    ],
)
def test_free_text_redaction_on_all_supported_sources(embedded):
    trace = booking(input=f"Hotel in Berlin\n{embedded}", output=f"Booked tomorrow\n{embedded}")
    trace.spans = [
        Span(
            span_id=uuid4(),
            trace_id=trace.trace_id,
            name="reserve",
            kind="TOOL",
            started_at=trace.started_at,
            input={"notes": embedded},
            output={"status": "success", "reference": embedded},
        ),
        Span(
            span_id=uuid4(),
            trace_id=trace.trace_id,
            name="guide",
            kind="RETRIEVER",
            started_at=trace.started_at,
            output={"documents": [{"text": f"available tomorrow\n{embedded}"}]},
        ),
    ]
    ev = project(trace, trace_budget=24000)
    assert ev.projection.bundle and "Berlin" in ev.projection.state
    assert "restricted" not in ev.projection.state
    assert "restricted" not in str(ev.manifest)
    assert all(ref["availability"] == "redacted" for ref in ev.manifest)


def test_nested_customer_fields_and_provider_blocks_are_suppressed_before_serialization():
    trace = booking(
        input={
            "order": {"billing": [{"reference": "restricted id", "city": "Paris"}]},
            "HTTPAuthorization": "restricted auth",
            "card number": "restricted card",
            "Private Key": "restricted key",
            "attrs": [{"Key": "accessToken", "Value": "restricted access"}],
            "parts": [
                {"type": "reasoning_content", "text": "restricted private"},
                {"type": "function_call", "arguments": {"input": "restricted internal"}},
            ],
            "data": '{"billing":{"reference":"restricted encoded"}}',
            "credentials": ["restricted pass"],
        }
    )
    ev = project(trace, policy=Policy(cap=2, excluded_fields=("billing.reference",)))
    assert "Paris" in ev.projection.state and "restricted" not in ev.projection.state
    assert ev.manifest[0]["availability"] == "redacted"


def test_redacted_only_request_is_not_evidence_of_a_successful_execution():
    for data in (
        {"token": "restricted"},
        {"content": "Bearer restricted"},
        '{"password":"restricted"}',
        {"nested": [{"reasoning": "restricted"}]},
        [{"type": "reasoning", "text": "restricted"}],
        "Authorization: Bearer restricted",
    ):
        ev = project(booking(input=data))
        assert not ev.projection.bundle and not ev.projection.state


def test_nested_content_redaction_marks_exact_document_and_suppresses_hidden_arguments():
    trace = booking()
    trace.spans = [
        Span(
            span_id=uuid4(),
            trace_id=trace.trace_id,
            name="retrieve",
            kind="RETRIEVER",
            started_at=trace.started_at,
            output={"documents": [{"text": "item in Paris", "metadata": "restricted id"}]},
        ),
        Span(
            span_id=uuid4(),
            trace_id=trace.trace_id,
            name="reserve",
            kind="TOOL",
            started_at=trace.started_at,
            input={"apiKey": "restricted"},
            output={"item": "Paris"},
        ),
    ]
    ev = project(trace, trace_budget=20000)
    assert "item in Paris" in ev.projection.state and "restricted" not in ev.projection.state
    assert "argument_correctness" in ev.projection.skipped
    assert any(item["field"] == "output.documents[0].text" for item in ev.manifest)


@pytest.mark.parametrize(
    "field",
    ["documents.text", "output.documents[0].text", "output.documents", "retrieval_context", "text"],
)
def test_retrieval_paths_cannot_bypass_project_field_exclusions(field):
    trace = booking()
    trace.spans = [
        Span(
            trace_id=trace.trace_id,
            span_id=uuid4(),
            name="lookup",
            kind="RETRIEVER",
            started_at=trace.started_at,
            output={"documents": [{"text": "restricted result"}, {"text": "restricted sibling"}]},
        )
    ]
    ev = project(trace, policy=Policy(cap=2, excluded_fields=(field,)), trace_budget=24000)
    assert "restricted" not in ev.projection.state
    assert ev.projection.skipped["faithfulness"] == "retrieval coverage incomplete"


@pytest.mark.parametrize(
    "newest",
    [
        {"role": "user", "content": {"password": "restricted"}},
        {"role": "user", "content": [{"type": "thinking", "text": "restricted"}]},
        {"role": "user", "content": "restricted", "tool_call_id": "private"},
        {"role": "user", "content": {"toolResult": {"result": "restricted"}}},
    ],
)
def test_hidden_last_user_turn_never_substitutes_an_older_request(newest):
    trace = booking(input={"messages": [{"role": "user", "content": "previous"}, newest]})
    ev = project(trace)
    assert not ev.projection.state and not ev.projection.bundle


@pytest.mark.parametrize("field", ["input.messages", "input.messages[1].content", "input.messages.content"])
def test_qualified_message_exclusion_omits_the_entire_visible_turn(field):
    trace = booking(input={"messages": [{"role": "user", "content": "restricted"}]})
    assert not project(trace, policy=Policy(cap=2, excluded_fields=(field,))).projection.bundle


@pytest.mark.parametrize(
    ("description", "exclusions"),
    [
        ("Authorization: Bearer restricted", ()),
        ("restricted", ("metadata.miner.available_tools",)),
        ("restricted", ("available_tools.description",)),
        ("restricted", ("available_tools.reserve",)),
    ],
)
def test_tool_selection_requires_safe_descriptions(description, exclusions):
    trace = booking(metadata={"miner.available_tools": {"reserve": description}, "miner.expected_tools": ["reserve"]})
    trace.spans = [
        Span(
            trace_id=trace.trace_id,
            span_id=uuid4(),
            name="reserve",
            kind="TOOL",
            started_at=trace.started_at,
            input={"city": "Berlin"},
            output="Ok",
        )
    ]
    ev = project(trace, policy=Policy(cap=2, excluded_fields=exclusions), trace_budget=24000)
    assert "restricted" not in ev.projection.state and "Berlin" in ev.projection.state
    assert "tool_correctness" in ev.projection.skipped


@pytest.mark.parametrize(
    "marker",
    [
        {"thought": True},
        {"type": "thinking"},
        {"type": "reasoning_text"},
        {"type": "redacted_thinking"},
        {"role": "analysis"},
        {"channel": "analysis"},
        {"role": "developer"},
        {"type": "tool_result"},
        {"functionResponse": {"name": "lookup", "response": {}}},
        {**{f"f{n}": n for n in range(64)}, "type": "reasoning"},
    ],
)
def test_private_blocks_stay_private_in_messages_tools_and_retrieval(marker):
    private = {"text": "restricted", **marker}
    trace = booking(
        input={"messages": [{"role": "user", "content": [private, {"text": "Oslo request"}]}]},
        output={"role": "assistant", "content": [private, {"text": "Oslo reply"}]},
    )
    trace.spans = [
        Span(
            trace_id=trace.trace_id,
            span_id=uuid4(),
            name="reserve",
            kind="TOOL",
            started_at=trace.started_at,
            input={"city": "Oslo", "extra": [private]},
            output={"booking": "sent", "extra": [private]},
        ),
        Span(
            trace_id=trace.trace_id,
            span_id=uuid4(),
            name="lookup",
            kind="RETRIEVER",
            started_at=trace.started_at,
            output={"documents": [private, {"text": "partial source"}]},
        ),
    ]
    ev = project(trace, trace_budget=24000)
    assert "Oslo request" in ev.projection.state and "Oslo reply" in ev.projection.state
    assert "restricted" not in ev.projection.state
    assert ev.projection.skipped["faithfulness"] == "retrieval coverage incomplete"
    assert "partial source" not in ev.projection.state


@pytest.mark.parametrize(
    ("request_data", "exclusion"),
    [
        ({"role": "user", "content": "restricted"}, "input.content"),
        ([{"role": "user", "content": "restricted"}], "input[0].content"),
        ([{"role": "user", "content": "restricted"}], "input.messages.content"),
        ({"messages": [{"role": "user", "content": "restricted"}]}, "input.messages.0.content"),
        ({"contents": [{"role": "user", "parts": [{"text": "restricted"}]}]}, "input.contents.parts.text"),
        ({"role": "user", "parts": [{"text": "restricted"}]}, "input.parts[0].text"),
        ({"role": "user", "content": [{"type": "input_text", "text": "restricted"}]}, "input.content.text"),
        ({"input": [{"role": "user", "content": "restricted"}]}, "input.input[0].content"),
    ],
)
def test_path_exclusions_use_the_original_source_shape(request_data, exclusion):
    ev = project(booking(input=request_data), policy=Policy(cap=2, excluded_fields=(exclusion,)))
    assert not ev.projection.bundle and "restricted" not in ev.projection.state


@pytest.mark.parametrize(
    ("request_data", "reply"),
    [
        (
            {
                "contents": [
                    {"role": "user", "parts": [{"text": "restricted history"}]},
                    {"role": "model", "parts": [{"text": "restricted history"}]},
                    {"role": "user", "parts": [{"text": "Oslo request"}]},
                ]
            },
            {"role": "model", "parts": [{"thought": True, "text": "restricted"}, {"text": "Oslo reply"}]},
        ),
        (
            [{"role": "user", "content": [{"type": "input_text", "text": "Oslo request"}]}],
            {"role": "assistant", "content": [{"type": "output_text", "text": "Oslo reply"}]},
        ),
        (
            '{"messages":[{"role":"user","content":"restricted history"},{"role":"user","content":"Oslo request"}]}',
            {
                "output": [
                    {"type": "reasoning", "text": "restricted"},
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Oslo reply"}],
                    },
                ],
                "id": "restricted unrelated",
            },
        ),
    ],
)
def test_only_last_visible_parts_enter_the_projection(request_data, reply):
    state = project(booking(input=request_data, output=reply)).projection.state
    assert "Oslo request" in state and "Oslo reply" in state and "restricted" not in state


@pytest.mark.parametrize(
    "newest",
    [
        {"role": "user", "parts": [{"functionResponse": {"name": "lookup", "response": {"data": "restricted"}}}]},
        {"role": "user", "parts": [{"thought": True, "text": "restricted"}]},
        {"role": "user", "parts": [{"inlineData": {"data": "restricted", "mimeType": "image/png"}}]},
    ],
)
def test_hidden_parts_never_select_an_earlier_task(newest):
    trace = booking(input={"contents": [{"role": "user", "parts": [{"text": "previous"}]}, newest]})
    assert not project(trace).projection.bundle


def test_private_document_envelope_is_not_unwrapped():
    trace = booking()
    trace.spans = [
        Span(
            trace_id=trace.trace_id,
            span_id=uuid4(),
            name="lookup",
            kind="RETRIEVER",
            started_at=trace.started_at,
            output={"documents": [{"text": "restricted"}], "channel": "analysis"},
        )
    ]
    ev = project(trace, trace_budget=24000)
    assert "restricted" not in ev.projection.state
    assert ev.projection.skipped["faithfulness"] == "retrieval coverage incomplete"


@pytest.mark.parametrize(
    "field",
    [
        "system",
        "systemInstruction",
        "developerPrompt",
        "chainOfThought",
        "tool_definitions",
        "toolsCalled",
        "available_tools",
        "expectedTools",
        "function_calls",
        "retrieval_context",
        "retrieved_documents",
        "documentChunks",
    ],
)
def test_visible_io_does_not_resend_structured_provider_envelopes(field):
    t = booking(
        input={"question": "Find Oslo", field: ["restricted"]},
        output={"answer": "In Norway", "context": {field: "restricted"}},
        session_id="map",
    )
    for scope in ("trace", "session"):
        data = project(t, kind=scope, policy=Policy(cap=2, share_tools=False, share_retrieval=False))
        assert data.projection.bundle and "Oslo" in data.projection.state and "In Norway" in data.projection.state
        assert "restricted" not in data.projection.state


@pytest.mark.parametrize(
    "value",
    [
        {"id": 4, "text": "restricted", "isThought": "True"},
        {"id": 4, "text": "restricted", "thought": " TRUE "},
        '{"chainOfThought": "restricted unfinished',
        '[{"type": "reasoning", "text": "restricted unfinished',
        "<think>restricted <think>restricted</think>restricted</think>Books",
        "<analysis>restricted<thought>restricted</thought>restricted</analysis>Books",
        "restricted</reasoning>Books",
    ],
)
def test_ambiguous_streamed_private_content_is_never_egressed(value):
    data = project(booking(output={"body": value, "visible": "Oslo"}))
    assert data.projection.bundle and "Oslo" in data.projection.state
    assert "restricted" not in data.projection.state


@pytest.mark.parametrize("field", ["documents", "chunks", "context", "sources", "retrievedContext"])
def test_retrieval_switch_also_excludes_documents_nested_in_visible_io_and_tools(field):
    t = booking(input={"question": "Oslo", field: ["restricted"]})
    t.spans = [
        Span(
            trace_id=t.trace_id,
            span_id=uuid4(),
            name="lookup",
            kind="TOOL",
            started_at=t.started_at,
            input={"query": "Oslo", field: "restricted"},
            output={"ok": True, field: "restricted"},
        )
    ]
    data = project(t, policy=Policy(cap=2, share_retrieval=False))
    assert "Oslo" in data.projection.state and "lookup" in data.projection.state
    assert "restricted" not in data.projection.state


@pytest.mark.parametrize(
    "record",
    [
        {"order.billing.reference": "restricted"},
        {"order[billing][reference]": "restricted"},
        {"order": {"billing.reference": "restricted"}},
        {"order": {"billing": [{"reference": "restricted"}]}},
    ],
)
def test_qualified_exclusions_also_match_nested_flattened_keys(record):
    t = booking(input={"question": "Oslo", **record})
    data = project(t, policy=Policy(cap=2, excluded_fields=("billing.reference",)))
    assert "Oslo" in data.projection.state and "restricted" not in data.projection.state


@pytest.mark.parametrize(
    ("guidance", "expected"), [([], 0.0), (["BookV1"], 1.0), (None, None), ("[]", None), (["", "BookV1"], None)]
)
def test_no_tool_instruction_is_distinct_from_missing_or_invalid_telemetry(guidance, expected):
    trace = booking(metadata={"miner.available_tools": {"BookV1": "Book"}, "miner.expected_tools": guidance})
    only = Policy(mode="custom", cap=2, metrics=("tool_correctness",), session_enabled=False)
    assert project(trace, policy=only).projection.bundle is None
    trace.spans = [
        Span(
            trace_id=trace.trace_id,
            span_id=uuid4(),
            kind="TOOL",
            name="BookV1",
            input={"item": "room"},
            output={"ok": True},
            started_at=trace.started_at,
        )
    ]
    projection = project(trace, policy=only).projection
    assert projection.tool_match == expected
    assert "expected_tools" not in projection.state
    if expected is None:
        assert projection.bundle is None
        return
    bundle = projection.bundle
    answers = {
        k: Answer(
            probabilities=tuple(float(i == len(q.levels) - 1) for i in range(len(q.levels))),
            confidence=1,
            reported_score=len(q.levels) - 1,
        )
        for k, q in bundle.questions.items()
    }
    verdict = score_bundle(bundle, answers, {}, tool_match=projection.tool_match)["tool_correctness"]
    assert verdict.score == expected and verdict.passed is bool(expected)
    assert not verdict.diagnostic_only


@pytest.mark.parametrize(
    "hidden",
    [
        "Authorization: Bearer withhold",
        {"role": "assistant", "content": "[redacted]"},
        {"role": "assistant", "content": [{"type": "text", "text": "[REDACTED]"}]},
        {"token": "withhold"},
        {"messages": [{"role": "assistant", "content": "withhold"}]},
        {"role": "assistant", "content": [{"type": "thought", "text": "withhold"}]},
        {"role": "assistant", "content": [{"type": "confirmation_card", "summary": "Booking confirmed"}]},
    ],
)
def test_removed_session_reply_does_not_create_an_unanswered_request(hidden):
    a = booking(session_id="visit")
    b = booking(
        session_id="visit",
        project_id=a.project_id,
        started_at=a.started_at + timedelta(minutes=2),
        input="Send the receipt",
        output=hidden,
    )
    policy = Policy(cap=20, excluded_fields=("output.messages.content",))
    ev = project(a, b, kind="session", policy=policy)
    assert ev.reason == "missing visible turn"
    assert not ev.projection.bundle and not ev.projection.state and not ev.manifest
    # In contrast a genuinely unanswered follow-up still belongs to the conversation.
    b.output = None
    candidate = project(a, b, kind="session", policy=policy)
    assert candidate.projection.bundle and "Send the receipt" in candidate.projection.state


def test_grounded_reply_cannot_stand_in_for_redacted_task_evidence():
    from app.core.evals.decisions.schema import MetricVerdict
    from app.core.miner.entities import assess_quality, Quality

    trace = booking(input={"token": "withhold"})
    trace.spans = [
        Span(
            trace_id=trace.trace_id,
            span_id=uuid4(),
            kind="RETRIEVER",
            name="rooms",
            started_at=trace.started_at,
            output=["Reservable rooms on Friday."],
        )
    ]
    ev = project(trace)
    assert ev.projection.bundle and [r.metric_name for r in ev.projection.bundle.recipes] == ["faithfulness"]
    assert ev.projection.skipped["answer_relevancy"] == "missing input"
    verdict = MetricVerdict(score=1, threshold=0.5, passed=True, compatibility_confidence=1, contributions=(1, 1, 1))
    assert assess_quality({"faithfulness": verdict}, ev) == Quality.UNCERTAIN
    only = Policy(mode="custom", cap=20, metrics=("faithfulness",), session_enabled=False)
    assert assess_quality({"faithfulness": verdict}, project(trace, policy=only)) == Quality.PASSED
