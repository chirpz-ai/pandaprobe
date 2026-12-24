"""Check the shared engine at the LiteLLM System One boundary with synthetic decisions."""

import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import litellm
import pytest
from litellm.types.decisions import DecisionsRequest, DecisionsResponse, ScoreQuestion

from app.core.evals.decisions.schema import Bundle, Choice, Noul, Recipe, Score
from app.core.evals.decisions.scoring import pack, score_bundle, unpack
from app.infrastructure.llm.decisions import DecisionError, normalize_provider_response, provider_error
from app.infrastructure.llm.engine import LLMEngine
from app.registry.settings import settings


@pytest.fixture
def bundle(monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "shared-gemini-key")
    return Bundle(
        recipes=(
            Recipe(
                metric_name="test",
                scope="trace",
                template_revision="1",
                requires=("input",),
                questions=(
                    Noul(instructions="Yes?"),
                    Score(instructions="Grade", levels=("No", "Yes")),
                    Choice(instructions="Choose", options={"a": 1, "b": 0, "na": None}),
                    Noul(instructions="No?"),
                ),
            ),
        ),
        extractor="1",
        model=settings.EVAL_DECISION_MODEL,
    )


@pytest.fixture
def payload():
    return {
        "model": settings.EVAL_DECISION_MODEL,
        "answers": {
            "test_q0": {"type": "noul", "noul": 1, "confidence": 1},
            "test_q1": {
                "type": "score",
                "probabilities": {"1": 0.25, "0": 0.75},
                "score": 0.25,
                "legend": {"0": "No", "1": "Yes"},
                "confidence": 0.45,
            },
            "test_q2": {
                "type": "choice",
                "choice": "a",
                "probabilities": {"a": 0.6, "b": 0.2, "na": 0.2},
                "confidence": 0.6,
            },
            "test_q3": {"type": "noul", "noul": 0, "confidence": 1},
        },
        "usage": {
            "input_tokens": 12,
            "output_tokens": 0,
            "total_tokens": 12,
            "input_tokens_by_modality": [{"modality": "text", "tokens": 12}],
        },
    }


@pytest.fixture
def sdk(monkeypatch):
    monkeypatch.delenv("GEMINI_API_BASE", raising=False)
    call = AsyncMock()
    monkeypatch.setattr(litellm, "asystemone", call)
    return call


@pytest.fixture
def engine(monkeypatch, sdk):
    monkeypatch.setattr(LLMEngine, "_sync_credentials", lambda self: None)
    return LLMEngine()


async def test_single_systemone_call_uses_shared_credentials(sdk, engine, bundle, payload, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "unrelated")
    monkeypatch.setattr(litellm, "acompletion", AsyncMock())
    sdk.return_value = DecisionsResponse.model_validate(payload)
    result = await engine.decide("synthetic", bundle)
    sdk.assert_awaited_once()
    litellm.acompletion.assert_not_called()
    request = sdk.await_args.kwargs
    assert {"api_base", "base_url", "client", "messages"}.isdisjoint(request)
    assert request["api_key"] == "shared-gemini-key"
    assert request["timeout"] == settings.MINER_TIMEOUT_SECONDS and request["num_retries"] == 0
    assert request["no-log"] and not request["caching"]
    assert request["model"] == settings.EVAL_DECISION_MODEL
    assert request["state"] == "synthetic"
    assert list(request["questions"]) == list(bundle.questions)
    assert request["questions"]["test_q2"]["criteria"] == {"a": "", "b": "", "na": ""}
    assert result.input_tokens == 12 and result.cost_nano_usd == 1200
    assert result.price_revision == "gemini-paid-20261215"
    assert result.model == bundle.model and result.model_revision is None
    assert unpack(bundle, pack(bundle, result.answers)) == result.answers
    verdict = score_bundle(bundle, result.answers, {})["test"]
    assert verdict.score == pytest.approx(0.5) and verdict.compatibility_confidence == 0.45


async def test_short_model_name_preserves_scan_identity(engine, sdk, monkeypatch, bundle, payload):
    from tests.benchmarks.canary import custom_panel

    original = custom_panel()[0][0]
    monkeypatch.setattr(settings, "EVAL_DECISION_MODEL", "gemini-decision-2")
    assert custom_panel()[0][0].key == original.key
    sdk.return_value = DecisionsResponse.model_validate(payload)
    await engine.decide("state", bundle)
    assert sdk.await_args.kwargs["model"] == "gemini/gemini-decision-2"


async def test_both_catalogs_validate_with_installed_litellm(engine, sdk, bundle):
    from tests.benchmarks.canary import custom_panel, panel
    from tests.miner_receipts import receipts

    frames = panel()[0] + custom_panel()[0]
    raw = receipts(frames)
    for frame in frames:
        payload = raw[frame.key]
        sdk.return_value = DecisionsResponse.model_validate(
            {
                "model": frame.bundle.model,
                "answers": payload["answers"],
                "usage": {"input_tokens": 121, "output_tokens": 0},
            }
        )
        response = await engine.decide(frame.state, frame.bundle)
        request = sdk.await_args.kwargs
        typed = DecisionsRequest.model_validate({k: request[k] for k in ("model", "questions", "state")})
        assert typed.state == frame.state
        assert list(typed.questions) == list(frame.bundle.questions)
        assert response.answers.keys() == frame.bundle.questions.keys()
        scored = score_bundle(frame.bundle, response.answers, {}, tool_match=frame.tool_match)
        for name, verdict in scored.items():
            # Trace 82 deliberately calls the wrong tool. The local match still limits its score.
            expected = frame.tool_match if name == "tool_correctness" else 1
            assert verdict.score == expected
    assert sdk.await_count == len(frames) == 81


async def test_custom_destination_blocks_dispatch(monkeypatch, sdk, engine, bundle):
    from app.infrastructure.queue.miner import readiness

    monkeypatch.setattr(settings, "MINER_DIGEST_KEY", "test-digest-key-" * 3)
    monkeypatch.setenv("GEMINI_API_BASE", "https://example.invalid")
    assert readiness() == "configuration_error"
    with pytest.raises(DecisionError, match="unsupported_endpoint"):
        await engine.decide("synthetic", bundle)
    sdk.assert_not_called()
    monkeypatch.delenv("GEMINI_API_BASE")
    assert readiness() == "ready"


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p["answers"].pop("test_q0"),
        lambda p: p["answers"].update(extra={}),
        lambda p: p["answers"]["test_q1"].update(legend={"0": "Yes", "1": "No"}),
        lambda p: p["answers"]["test_q1"].update(score=2),
        lambda p: p["answers"]["test_q2"].update(probabilities={"a": 0.6, "b": 0.5, "na": 0.1}),
        lambda p: p["answers"]["test_q0"].update(noul=float("nan")),
        lambda p: p["answers"]["test_q3"].update(type="score"),
        lambda p: p["usage"].update(input_tokens=0),
        lambda p: p["usage"].update(total_tokens=77),
        lambda p: p["usage"].pop("output_tokens"),
        lambda p: p["usage"].update(input_tokens=True),
        lambda p: p["usage"].update(output_tokens=False),
        lambda p: p["usage"].update(total_tokens=12.0),
        lambda p: p["usage"].update(input_tokens_by_modality=[{"modality": "image", "tokens": 12}]),
        lambda p: p.update(model_version=" "),
        lambda p: p.update(model_version=1234),
        lambda p: p["usage"].update(output_tokens=1),
        lambda p: p["usage"].update(total_output_tokens=1),
        lambda p: p["usage"].update(total_input_tokens=999),
        lambda p: p.pop("usage"),
        lambda p: p.update(model="gemini/gemini-decision-1"),
        lambda p: p["answers"]["test_q0"].update(confidence=0.1),
        lambda p: p["answers"]["test_q1"].update(legend={"0": "No"}),
        lambda p: p["answers"]["test_q2"].pop("confidence"),
        lambda p: p["answers"]["test_q2"].update(choice="b"),
    ],
)
def test_invalid_bundle_fails_closed(bundle, payload, change):
    change(payload)
    with pytest.raises(DecisionError, match="invalid_response"):
        normalize_provider_response(bundle, payload)


def test_price_revision_follows_unit_cost_without_changing_inference_identity(monkeypatch, bundle, payload):
    revision = bundle.revision
    original = normalize_provider_response(bundle, payload)
    monkeypatch.setattr(settings, "MINER_INPUT_NANO_USD", 125)
    current = normalize_provider_response(bundle, payload)
    assert current.price_revision != original.price_revision
    assert current.cost_nano_usd == current.input_tokens * 125
    assert bundle.revision == revision


@pytest.mark.parametrize(
    "field,value",
    [
        ("MINER_INPUT_NANO_USD", 0),
        ("GEMINI_API_KEY", ""),
        ("GEMINI_API_KEY", "   "),
        ("EVAL_DECISION_MODEL", "vertex_ai/gemini-3.5-flash-lite"),
    ],
)
async def test_no_dispatch_without_safe_configuration(bundle, monkeypatch, sdk, engine, field, value):
    monkeypatch.setattr(settings, field, value)
    with pytest.raises(DecisionError):
        await engine.decide("synthetic", bundle)
    sdk.assert_not_called()


async def test_reject_non_gemini_configuration_even_if_bundle_matches(bundle, monkeypatch, sdk, engine):
    model = "openai/gpt-4o-mini"
    monkeypatch.setattr(settings, "EVAL_DECISION_MODEL", model)
    with pytest.raises(DecisionError, match="unsupported_model"):
        await engine.decide("synthetic", bundle.model_copy(update={"model": model}))
    sdk.assert_not_called()


def test_bundle_rejects_unknown_fields_and_identifies_the_model(bundle):
    with pytest.raises(ValueError, match="extra_forbidden"):
        Bundle.model_validate({**bundle.model_dump(mode="json"), "unknown": "field"})
    assert bundle.model_copy(update={"model": "other"}).revision != bundle.revision


def test_choice_slot_order_survives_json_object_reordering():
    recipe = Recipe(
        metric_name="example",
        scope="trace",
        template_revision="pinned",
        requires=("input",),
        questions=(Choice(instructions="Observed?", options={"yes": 1, "absent": None, "no": 0}),),
    )
    original = Bundle(recipes=(recipe,), model="decision", extractor="local")
    stored = Bundle.model_validate(json.loads(json.dumps(original.model_dump(mode="json"), sort_keys=True)))
    assert original.revision == stored.revision
    answers = unpack(stored, [0.8, 0.1, 0.1])
    assert score_bundle(stored, answers, {})["example"].score == pytest.approx(8 / 9)
    with pytest.raises(ValueError):
        Choice(instructions="Observed?", options={"yes": 1, "no": 0}, order=("yes", "yes"))


@pytest.mark.parametrize("has_usage", [False, True])
async def test_safety_block_is_unassessed_with_separate_cost(engine, sdk, bundle, payload, has_usage):
    payload["answers"] = {}
    payload["prompt_feedback"] = {"block_reason": "safety", "block_reason_message": "private"}
    if not has_usage:
        payload.pop("usage")
    sdk.return_value = DecisionsResponse.model_validate(payload)
    with pytest.raises(DecisionError, match="safety_blocked") as exc:
        await engine.decide("synthetic", bundle)
    assert not exc.value.retryable and "private" not in str(exc.value)
    assert exc.value.tokens == (12 if has_usage else None)


@pytest.mark.parametrize("status,code,delay", [(429, "rate_limit", 7), (503, "provider_unavailable", 0)])
async def test_retry_hints_are_used_when_litellm_supplies_them(status, code, delay, sdk, engine, bundle):
    if status == 429:
        sdk.side_effect = litellm.RateLimitError("private", "gemini", bundle.model, headers={"Retry-After": "7"})
    else:
        sdk.side_effect = litellm.ServiceUnavailableError("private", "gemini", bundle.model)
    with pytest.raises(DecisionError) as caught:
        await engine.decide("synthetic", bundle)
    sdk.assert_awaited_once()
    assert caught.value.retryable and caught.value.retry_after == delay
    assert str(caught.value) == code


@pytest.mark.parametrize("value", ["-11", "nan", "inf", "garbage"])
def test_unsafe_retry_after_is_ignored(value):
    error = Exception("private")
    error.status_code = 429
    error.response = SimpleNamespace(headers={"retry-after": value})
    assert provider_error(error).retry_after == 0


def test_retry_after_accepts_server_date():
    error = Exception("private")
    error.status_code = 503
    retry = format_datetime(datetime.now(UTC) + timedelta(seconds=60), usegmt=True)
    error.response = SimpleNamespace(headers={"retry-after": retry})
    assert 55 < provider_error(error).retry_after <= 60


async def test_timeout_and_cancellation_do_not_trigger_a_second_call(sdk, engine, bundle, monkeypatch):
    async def pending(**kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(settings, "MINER_TIMEOUT_SECONDS", 0.01)
    sdk.side_effect = pending
    with pytest.raises(DecisionError, match="timeout") as exc:
        await engine.decide("synthetic", bundle)
    assert exc.value.retryable
    sdk.assert_awaited_once()
    sdk.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await engine.decide("synthetic", bundle)
    assert sdk.await_count == 2


async def test_concurrent_provider_receipts_never_cross(engine, sdk, bundle, payload):
    async def respond(**request):
        index = int(request["state"])
        await asyncio.sleep((12 - index) / 1000)
        raw = deepcopy(payload)
        raw["model_version"] = f"decision-{index}"
        p = index / 12
        raw["answers"]["test_q0"].update(noul=p, confidence=max(p, 1 - p))
        if index == 5:
            raw["answers"]["unexpected"] = raw["answers"]["test_q3"]
        return DecisionsResponse.model_validate(raw)

    sdk.side_effect = respond
    results = await asyncio.gather(*(engine.decide(str(i), bundle) for i in range(12)), return_exceptions=True)
    assert sdk.await_count == 12
    for i, response in enumerate(results):
        if i == 5:
            assert isinstance(response, DecisionError) and response.code == "invalid_response"
        else:
            assert not isinstance(response, BaseException)
            assert response.model_revision == f"decision-{i}" and response.answers["test_q0"].probabilities == (
                i / 12,
            )


@pytest.mark.parametrize(
    "key",
    [" leading", "trailing ", "internal\tcontrol", "line\nbreak", "a\u00a0b", "a\x00b", "a\x7fb", "é" * 129],
)
def test_choice_rejects_nonportable_keys(key):
    with pytest.raises(ValueError, match="option"):
        Choice(instructions="Select", options={"okay": 1, key: 0})


def test_generated_ids_apply_direct_provider_length_and_character_rules(bundle):
    recipe = bundle.recipes[0]
    q = recipe.questions[0]
    for name in ("", "name space", "name.with.punctuation", "é", "q" * 62):
        with pytest.raises(ValueError):
            Recipe(metric_name=name, scope="trace", template_revision="one", requires=(), questions=(q,))
    longest = Recipe(metric_name="q" * 61, scope="trace", template_revision="one", requires=(), questions=(q,) * 10)
    assert len(max(Bundle(recipes=(longest,), model=settings.EVAL_DECISION_MODEL, extractor="1").questions)) == 64
    extra = longest.model_copy(update={"questions": (q,) * 11})
    with pytest.raises(ValueError, match="key"):
        Bundle(recipes=(extra,), model=settings.EVAL_DECISION_MODEL, extractor="1")
    thousand = recipe.model_copy(update={"questions": (q,) * 1000})
    assert len(Bundle(recipes=(thousand,), model=settings.EVAL_DECISION_MODEL, extractor="1").questions) == 1000
    with pytest.raises(ValueError, match="Too many"):
        Bundle(
            recipes=(recipe.model_copy(update={"questions": (q,) * 1001}),),
            model=settings.EVAL_DECISION_MODEL,
            extractor="1",
        )


def test_choice_accepts_named_options_and_ties_use_utf8_order(bundle, payload):
    choice = Choice(instructions="Select", options={"é" * 128: 0, "the first": 1, "the second": None})
    recipe = bundle.recipes[0]
    custom = recipe.model_copy(update={"questions": (*recipe.questions[:2], choice, recipe.questions[-1])})
    updated = bundle.model_copy(update={"recipes": (custom,)})
    payload["answers"]["test_q2"].update(
        choice="the first", probabilities={"é" * 128: 0.5, "the first": 0.5, "the second": 0}, confidence=0.5
    )
    result = normalize_provider_response(updated, payload)
    assert result.answers["test_q2"].probabilities == (0.5, 0.5, 0.0)
    payload["answers"]["test_q2"]["choice"] = "é" * 128
    with pytest.raises(DecisionError, match="invalid_response"):
        normalize_provider_response(updated, payload)


def test_score_level_bound_matches_systemone():
    levels = [str(k) for k in range(10)]
    assert Score(instructions="Grade", levels=levels).levels == tuple(levels)
    assert ScoreQuestion(type="score", instructions="Grade", criteria=levels).criteria
    with pytest.raises(ValueError):
        Score(instructions="Grade", levels=[*levels, "10"])
    with pytest.raises(ValueError):
        ScoreQuestion(type="score", instructions="Grade", criteria=[*levels, "10"])
