"""System One questions, response validation and error classification for LiteLLM."""

from __future__ import annotations

import math
import os
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import litellm
from litellm.llms.base_llm.decisions.transformation import DecisionsResponseValidationError

from app.core.evals.decisions.schema import Answer, Bundle, Choice, DecisionResponse, Noul, Score, TypedQuestion
from app.infrastructure.llm.providers import provider_key_from_model, resolve_model_string
from app.registry.settings import settings


class DecisionError(Exception):
    """A safe operational classification. Never propagate upstream bodies or keys."""

    def __init__(self, code: str, *, retryable: bool = False, retry_after: float = 0, tokens: int | None = None):
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after
        self.tokens = tokens
        super().__init__(code)


def check_configuration(model: str) -> None:
    """Confirm the configured direct Gemini destination and price before reserving work."""
    configured = resolve_model_string(settings.EVAL_DECISION_MODEL)
    if provider_key_from_model(configured) != "google_genai" or resolve_model_string(model) != configured:
        raise DecisionError("unsupported_model")
    if not settings.GEMINI_API_KEY.strip():
        raise DecisionError("credentials_missing")
    if settings.MINER_INPUT_NANO_USD <= 0:
        raise DecisionError("pricing_missing")
    # Only the direct Gemini destination is covered by project consent.
    if os.getenv("GEMINI_API_BASE"):
        raise DecisionError("unsupported_endpoint")


def provider_questions(bundle: Bundle) -> dict[str, dict[str, object]]:
    """Build LiteLLM's ordered question map. Weights, thresholds and option credits stay local."""
    questions = {}
    for key, q in bundle.questions.items():
        question: dict[str, object] = {"type": q.type, "instructions": q.instructions}
        if isinstance(q, Score):
            question["criteria"] = list(q.levels)
        elif isinstance(q, Choice):
            question["criteria"] = dict.fromkeys(q.order, "")
        questions[key] = question
    return questions


def _number(value: Any, maximum: float = 1.0) -> float:
    if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= maximum:
        raise ValueError("Invalid decision number.")
    return float(value)


def _parse_answer(q: TypedQuestion, raw: dict) -> Answer:
    if raw["type"] != q.type:
        raise ValueError("Question kind mismatch.")
    confidence = _number(raw["confidence"])
    if isinstance(q, Noul):
        p = _number(raw["noul"])
        if not math.isclose(confidence, max(p, 1 - p), abs_tol=1e-5):
            raise ValueError("Invalid yes/no confidence.")
        return Answer(probabilities=(p,), confidence=confidence)
    levels = raw["probabilities"]
    if isinstance(q, Score):
        legend = {str(i): label for i, label in enumerate(q.levels)}
        if raw["legend"] != legend:
            raise ValueError("Invalid rubric order.")
        labels = tuple(legend)
    else:
        labels = tuple(q.options)
    if set(levels) != set(labels):
        raise ValueError("Unexpected distribution keys.")
    p = tuple(_number(levels[key]) for key in labels)
    total = math.fsum(p)
    if not math.isclose(total, 1, abs_tol=1e-5):
        raise ValueError("Invalid distribution.")
    p = tuple(v / total for v in p)
    reported = None
    if isinstance(q, Score):
        reported = _number(raw["score"], len(labels) - 1)
        expected = math.fsum(i * v for i, v in enumerate(p))
        if not math.isclose(reported, expected, abs_tol=1e-4):
            raise ValueError("Unexpected provider score.")
    else:
        # Gemini orders exact ties by UTF-8 option ID, independently of
        # the caller's criterion order or the returned JSON key order.
        winner = min(labels, key=lambda name: (-levels[name], name.encode()))
        if raw["choice"] != winner or not math.isclose(confidence, max(p), abs_tol=1e-5):
            raise ValueError("Invalid choice.")
    return Answer(probabilities=p, confidence=confidence, reported_score=reported)


def price_revision() -> str:
    """Keep the original rate's receipt identity and label overrides by their actual unit cost."""
    rate = settings.MINER_INPUT_NANO_USD
    return "gemini-paid-20261215" if rate == 100 else f"gemini-input-{rate}-nano-usd"


def _input_tokens(usage: dict) -> int:
    # Offline Gemini canaries use the provider's total_* fields.
    count = usage.get("input_tokens", usage.get("total_input_tokens"))
    output = usage.get("output_tokens", usage.get("total_output_tokens"))
    total = usage.get("total_tokens", count)
    if type(count) is not int or not 0 < count <= 262144:
        raise ValueError("Invalid input token count.")
    if type(output) is not int or output != 0 or type(total) is not int or total != count:
        raise ValueError("Inconsistent usage.")
    if usage.get("total_input_tokens", count) != count or usage.get("total_output_tokens", output) != output:
        raise ValueError("Inconsistent provider usage.")
    if "input_tokens_by_modality" in usage:
        parts = usage["input_tokens_by_modality"]
        if (
            not isinstance(parts, list)
            or any(
                part["modality"] != "text" or type(part["tokens"]) is not int or part["tokens"] < 0 for part in parts
            )
            or sum(part["tokens"] for part in parts) != count
        ):
            raise ValueError("Inconsistent text usage.")
    return count


def normalize_provider_response(bundle: Bundle, payload: dict) -> DecisionResponse:
    """Validate all answers atomically and retain known provider costs on rejection."""
    tokens = None
    try:
        if "usage" in payload:
            tokens = _input_tokens(payload["usage"])
        if payload.get("prompt_feedback", {}).get("block_reason"):
            raise DecisionError("safety_blocked", tokens=tokens)
        if tokens is None:
            raise ValueError("Missing usage.")
        if "model" in payload and resolve_model_string(payload["model"]) != resolve_model_string(bundle.model):
            raise ValueError("Unexpected model.")
        revision = payload.get("model_version")
        if revision is not None and (not isinstance(revision, str) or not revision.strip() or len(revision) > 128):
            raise ValueError("Unexpected model revision.")
        questions = bundle.questions
        if payload["answers"].keys() != questions.keys():
            raise ValueError("Incomplete bundle.")
        return DecisionResponse(
            model=bundle.model,
            model_revision=revision,
            input_tokens=tokens,
            cost_nano_usd=tokens * settings.MINER_INPUT_NANO_USD,
            price_revision=price_revision(),
            answers={key: _parse_answer(q, payload["answers"][key]) for key, q in questions.items()},
        )
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise DecisionError("invalid_response", tokens=tokens) from None


def provider_error(exc: Exception) -> DecisionError:
    """Map LiteLLM failures without propagating credentials, prompts or response bodies."""
    status = getattr(exc, "status_code", None)
    if isinstance(exc, litellm.ContentPolicyViolationError):
        return DecisionError("safety_blocked")
    # LiteLLM wraps invalid responses in InternalServerError. Retrying won't fix them.
    if isinstance(exc.__cause__, DecisionsResponseValidationError):
        return DecisionError("invalid_response")
    if isinstance(exc, (TimeoutError, OSError, litellm.Timeout)) or status in (408, 504):
        return DecisionError("timeout", retryable=True)
    if status in (401, 403):
        return DecisionError("credentials_rejected")
    if status == 402:
        return DecisionError("provider_billing_unavailable")
    if status == 429 or (isinstance(status, int) and status >= 500):
        headers = getattr(exc, "headers", None) or getattr(getattr(exc, "response", None), "headers", {})
        value = headers.get("retry-after", headers.get("Retry-After", "0"))
        try:
            delay = float(value)
        except (TypeError, ValueError):
            try:
                delay = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                delay = 0
        return DecisionError(
            "rate_limit" if status == 429 else "provider_unavailable",
            retryable=True,
            retry_after=max(0, delay) if math.isfinite(delay) else 0,
        )
    return DecisionError("provider_contract")
