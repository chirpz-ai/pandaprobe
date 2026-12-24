"""DeepEval-compatible scoring adapted from the revision in THIRD_PARTY_NOTICES."""

from __future__ import annotations

import math
from collections.abc import Mapping

from app.core.evals.decisions.schema import Answer, Bundle, MetricVerdict, Noul, Score, TypedQuestion


def width(question: TypedQuestion) -> int:
    """Number of probability slots in the packed assessment."""
    if isinstance(question, Noul):
        return 1
    return len(question.levels if isinstance(question, Score) else question.options)


def contribution(question: TypedQuestion, answer: Answer) -> float | None:
    """Return expected credit. Exclude a Choice when inapplicable mass reaches half."""
    p = answer.probabilities
    if len(p) != width(question):
        raise ValueError("Answer width does not match the question.")
    if isinstance(question, Noul):
        return p[0]
    total = math.fsum(p)
    if not math.isclose(total, 1.0, abs_tol=1e-5):
        raise ValueError("Invalid probability mass.")
    if isinstance(question, Score):
        return math.fsum(i * v for i, v in enumerate(p)) / ((len(p) - 1) * total)
    credits = tuple(question.options.values())
    mass = math.fsum(v for v, c in zip(p, credits, strict=True) if c is not None)
    if mass <= total / 2:
        return None
    return math.fsum(v * c for v, c in zip(p, credits, strict=True) if c is not None) / mass


def score_bundle(
    bundle: Bundle, answers: Mapping[str, Answer], thresholds: Mapping[str, float], *, tool_match: float | None = None
) -> dict[str, MetricVerdict]:
    """Keep the official metric equation independent of the alerting policy."""
    if answers.keys() != bundle.questions.keys():
        raise ValueError("Incomplete decision bundle.")
    verdicts = {}
    for recipe in bundle.recipes:
        name = recipe.metric_name
        threshold = thresholds.get(name, recipe.threshold)
        values, confidence = [], []
        weighted = divisor = 0.0
        for i, question in enumerate(recipe.questions):
            answer = answers[f"{name}_q{i}"]
            value = contribution(question, answer)
            values.append(value)
            confidence.append(
                abs(2 * answer.probabilities[0] - 1) if isinstance(question, Noul) else answer.confidence
            )
            if value is not None:
                weighted += value * question.weight
                divisor += question.weight
        score = min(1.0, weighted / divisor) if divisor else None
        diagnostic = name == "tool_correctness" and "expected_tools" not in recipe.requires
        if diagnostic:
            score = None
        elif name == "tool_correctness":
            if tool_match is None or not 0 <= tool_match <= 1:
                raise ValueError("Tool Correctness requires expected-tool evidence.")
            score = min(tool_match, score) if score is not None else None
        passed = (
            None if score is None else (score >= threshold if recipe.direction == "higher" else score <= threshold)
        )
        verdicts[name] = MetricVerdict(
            score=score,
            threshold=threshold,
            passed=passed,
            compatibility_confidence=min(confidence),
            contributions=tuple(values),
            diagnostic_only=diagnostic,
        )
    return verdicts


def pack(bundle: Bundle, answers: Mapping[str, Answer]) -> list[float]:
    """Pack each distribution once, including non-derivable spread and reported score."""
    if bundle.questions.keys() != answers.keys():
        raise ValueError("Incomplete decision bundle.")
    result = []
    for key, question in bundle.questions.items():
        answer = answers[key]
        contribution(question, answer)
        result.extend(answer.probabilities)
        if isinstance(question, Score):
            if answer.reported_score is None:
                raise ValueError("Missing expected level.")
            result.extend([answer.confidence, answer.reported_score])
    return result


def unpack(bundle: Bundle, slots: list[float]) -> dict[str, Answer]:
    """Recover probabilities from a PostgreSQL real array using the original spec."""
    answers = {}
    i = 0
    for key, q in bundle.questions.items():
        p = slots[i : i + width(q)]
        if len(p) != width(q):
            raise ValueError("Missing probability slots.")
        i += len(p)
        score = None
        if isinstance(q, Score):
            confidence, score = slots[i : i + 2]
            i += 2
        else:
            confidence = max(p[0], 1 - p[0]) if isinstance(q, Noul) else max(p)
        answer = Answer(probabilities=tuple(p), confidence=confidence, reported_score=score)
        contribution(q, answer)
        answers[key] = answer
    if i != len(slots):
        raise ValueError("Unexpected probability slots.")
    return answers
