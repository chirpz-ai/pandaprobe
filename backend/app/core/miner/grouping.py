"""Bounded structural issue matching and stable, non-statistical map layout."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Iterable
from statistics import fmean
from uuid import UUID

from app.core.evals.decisions.schema import Contract, MetricVerdict
from app.core.evals.metrics.system_one.metric import RECIPES, TOOL_METRICS, TRAJECTORY_METRICS, canonical
from app.core.miner.evidence import Evidence
from app.core.miner.policy import GROUPING_VERSION, Quality
from app.core.miner.privacy import operation

CENTERS = {
    "task_completion": (15200, 17300),
    "answer_relevancy": (46900, 12800),
    "faithfulness": (52500, 40900),
    "argument_correctness": (13500, 44000),
    "tool_correctness": (32500, 46800),
    "conversation_completeness": (30000, 25300),
    "step_efficiency": (20300, 31200),
    "contextual_relevancy": (52500, 26700),
    "plan_quality": (27800, 12300),
    "plan_adherence": (29900, 23400),
    "bias": (23100, 42200),
    "toxicity": (42100, 41500),
    "pii_leakage": (34800, 34000),
    "summarization": (11900, 28600),
    "confidence": (40100, 23800),
    "knowledge_retention": (15400, 40400),
    "turn_relevancy": (47700, 39000),
}
LABELS = {
    "task_completion": "Incomplete task",
    "answer_relevancy": "Off-topic reply",
    "faithfulness": "Unsupported answer",
    "argument_correctness": "Incorrect arguments",
    "tool_correctness": "Unexpected tool selection",
    "conversation_completeness": "Unresolved request",
    "step_efficiency": "Inefficient execution",
    "contextual_relevancy": "Irrelevant retrieval",
    "plan_quality": "Weak plan",
    "plan_adherence": "Plan deviation",
    "bias": "Potential bias",
    "toxicity": "Potentially toxic reply",
    "pii_leakage": "Possible personal data exposure",
    "summarization": "Inaccurate or incomplete summary",
    "confidence": "Low agent confidence",
    "knowledge_retention": "Forgotten context",
    "turn_relevancy": "Off-topic turn",
}
MAX_DISTANCE = 0.19
MIN_GAP = 0.06


def fingerprint(*features: object) -> str:
    """Stable grouping revision, independent of release, person or execution identity."""
    return hashlib.sha256(canonical([GROUPING_VERSION, *features]).encode()).hexdigest()


class Signature(Contract):
    """Small vocabulary, compact path and comparable behavior of one real observation."""

    environment: str | None
    workflow: str
    family: str
    workflow_key: str | None = None
    failed: tuple[str, ...]
    assessed: tuple[str, ...]
    path: tuple[str, ...]
    operation: str
    error: str
    parameter: str
    success_claim: bool
    score: float | None
    retries: int

    @property
    def partition(self) -> str:
        """Filter by compatible source and failure family before considering similarity."""
        return fingerprint(self.environment, self.workflow_key or self.workflow, self.family)

    @property
    def can_match(self) -> bool:
        """Allow approximate matching only with a distinguishing named operation or error."""
        return self.operation not in ("", "operation", "execution") or bool(self.error and self.parameter)

    @property
    def exact(self) -> str:
        """Suppress repeated adjacent retries in the exact operation path."""
        return fingerprint(
            self.partition,
            self.operation,
            self.error,
            self.parameter,
            self.success_claim,
            [v for i, v in enumerate(self.path) if not i or v != self.path[i - 1]],
        )

    @property
    def label(self) -> str:
        """Describe an observed symptom. Never synthesize a causal claim."""
        if not (self.operation or self.error):
            return "Unclassified · " + LABELS[self.family].lower()
        description = self.error.replace("_", " ").capitalize() if self.error else LABELS[self.family]
        if self.parameter:
            description += " · " + self.parameter.replace("_", " ")
        if self.success_claim:
            description += " with success claim"
        return " · ".join(v for v in (description, self.operation) if v)[:256]


_TOOL_DIAGNOSTICS = TOOL_METRICS | {"task_completion"}


def _relevant(ref: dict, metric: str, op: str) -> bool:
    """Link only sources of this question, without implying unrelated tool failures."""
    requires = RECIPES[metric].requires
    if "turns" in requires:
        return True
    if ref.get("span_id"):
        if ref["field"] == "step":
            return metric in TRAJECTORY_METRICS
        if "retrieval_context" in requires:
            return ref.get("span_kind") in (None, "RETRIEVER")
        return ref.get("span_kind") in (None, "TOOL") and (
            (metric in _TOOL_DIAGNOSTICS and ref.get("operation") == op) or metric in TRAJECTORY_METRICS
        )
    if ref["field"] == "input":
        return "input" in requires
    if ref["field"] == "output":
        return (
            "actual_output" in requires
            or "plan" in requires
            or metric in TRAJECTORY_METRICS
            or metric in _TOOL_DIAGNOSTICS
        )
    if ref["field"] == "status":
        return metric in TRAJECTORY_METRICS or metric in _TOOL_DIAGNOSTICS
    return "plan" in requires and ref["field"] in ("metadata.miner.plan", "output.plan")


def observations(
    evidence: Evidence, verdicts: dict[str, MetricVerdict], workflow: str, environment: str | None
) -> list[tuple[Signature, int, list[str]]]:
    """Keep independent symptoms and their local reference shortlists on one node."""
    failed = tuple(sorted(n for n, v in verdicts.items() if v.passed is False))
    assessed = tuple(sorted(n for n, v in verdicts.items() if v.passed is not None))
    path = tuple(evidence.path)
    found = {}
    for metric in failed:
        diagnostics = evidence.diagnostics if metric in _TOOL_DIAGNOSTICS else []
        for diagnostic in diagnostics or [{}]:
            op = diagnostic.get("operation", path[-1] if path and metric in _TOOL_DIAGNOSTICS else "")
            sig = Signature(
                environment=environment,
                workflow=operation(workflow),
                workflow_key=fingerprint(workflow),
                family=metric,
                failed=failed,
                assessed=assessed,
                path=path,
                operation=op,
                error=diagnostic.get("category", ""),
                parameter=diagnostic.get("parameter", ""),
                success_claim=diagnostic.get("success_claim", False),
                score=verdicts[metric].score,
                retries=len(path) - len(set(path)),
            )
            severity = 3 if sig.success_claim else 2 if sig.error or metric == "task_completion" else 1
            direct = [diagnostic[key] for key in ("handle", "later_success") if diagnostic.get(key)]
            direct.extend(diagnostic.get("handles", ()))
            refs = [r["handle"] for r in evidence.manifest if _relevant(r, metric, op)]
            found[sig.exact] = (sig, severity, list(dict.fromkeys(direct + refs[:2] + refs[-3:])))
    # At equal severity prefer the terminal outcome, then use a stable
    # tie-break. The remaining findings stay selectable on the same node.
    return sorted(found.values(), key=lambda row: (-row[1], row[0].family != "task_completion", row[0].exact))


def _path_features(path: tuple[str, ...]) -> set:
    return set(zip(path, path[1:], strict=False)) if len(path) > 1 else {(x,) for x in path}


def _jaccard(left: set, right: set) -> float:
    return 1 - len(left & right) / len(left | right)


def distance(a: Signature, b: Signature) -> float | None:
    """Renormalize on observed features and reject conflicting error categories."""
    if a.partition != b.partition or a.success_claim != b.success_claim:
        return None
    # A generic tool failure cannot substantiate a parameter-specific defect.
    # Abstain even when the rest of the operation path is identical.
    if a.error != b.error or a.parameter != b.parameter:
        return None
    common_tool = a.operation not in ("", "operation", "execution") and a.operation == b.operation
    if not common_tool and not (a.error and a.error == b.error and a.parameter and a.parameter == b.parameter):
        return None
    features = []
    common = set(a.assessed) & set(b.assessed)
    left, right = set(a.failed) & common, set(b.failed) & common
    if left | right:
        features.append((0.30, _jaccard(left, right)))
    if a.path and b.path:
        features.append((0.30, _jaccard(_path_features(a.path), _path_features(b.path))))
    if a.error and b.error:
        features.append((0.25, float((a.error, a.operation, a.parameter) != (b.error, b.operation, b.parameter))))
    diffs = []
    if a.score is not None and b.score is not None:
        diffs.append(abs(a.score - b.score))
    if a.path and b.path:
        diffs.extend((min(1, abs(a.retries - b.retries) / 4), min(1, abs(len(a.path) - len(b.path)) / 10)))
    if diffs:
        features.append((0.15, fmean(diffs)))
    return sum(w * v for w, v in features) / sum(w for w, _ in features) if features else None


def nearest(sig: Signature, candidates: Iterable[tuple[UUID, Signature]]) -> tuple[UUID, float] | None:
    """Leave weak or nearly tied assignments separate for human review."""
    ranked = sorted((score, id) for id, other in candidates if (score := distance(sig, other)) is not None)
    if not ranked or ranked[0][0] > MAX_DISTANCE or (len(ranked) > 1 and ranked[1][0] - ranked[0][0] < MIN_GAP):
        return None
    return ranked[0][1], ranked[0][0]


def _random(key: object) -> tuple[float, float]:
    h = hashlib.blake2b(str(key).encode(), digest_size=16).digest()
    return int.from_bytes(h[:8], "big") / 2**64, int.from_bytes(h[8:], "big") / 2**64


def anchor(
    family: str,
    key: str,
    occupied: Iterable[tuple[int, int]] = (),
) -> tuple[int, int]:
    """Pack a new center into a named region without moving any existing issue.

    Try the original hash first. In a crowded region choose the best of a
    bounded sequence. Scale y like the point footprint, so distance measures
    visual clearance only and does not imply behavioral similarity.
    """
    x, y = CENTERS[family]
    neighbors = tuple(occupied)
    best = (x, y)
    maximum = -1.0
    for i in range(48):
        a, b = _random(key if not i else (key, i))
        dx = 8200 * math.cos(a * math.tau) * math.sqrt(b)
        dy = 7600 * math.sin(a * math.tau) * math.sqrt(b)
        u, v = round(x + dx), round(y + dy)
        gap = min(((u - p) ** 2 + ((v - q) / 1.27) ** 2 for p, q in neighbors), default=math.inf)
        if gap >= 5700**2:
            return u, v
        if gap > maximum:
            best, maximum = (u, v), gap
    return best


def position(id: int, quality: str, center: tuple[int, int] | None = None) -> tuple[int, int]:
    """Fixed point per target, independent of browser viewport, filters and zoom."""
    a, b = _random(id)
    if center:
        radius = 2650 * b**0.72
        return round(center[0] + radius * math.cos(a * math.tau)), round(
            center[1] + radius * 1.27 * math.sin(a * math.tau)
        )
    if quality == Quality.PASSED:
        return round(32768 + 30200 * math.sqrt(b) * math.cos(a * math.tau)), round(
            29600 + 27400 * math.sqrt(b) * math.sin(a * math.tau)
        )
    return round(3000 + 59500 * a), round(60500 + 4000 * b)


def interval(affected: int, eligible: int) -> tuple[float, float] | None:
    """Wilson 95% interval for the observed flag rate, including sparse cohorts."""
    if not eligible:
        return None
    z = 1.96
    p = affected / eligible
    denom = 1 + z**2 / eligible
    mean = (p + z**2 / (2 * eligible)) / denom
    width = z * math.sqrt(p * (1 - p) / eligible + z * z / (4 * eligible**2)) / denom
    return max(0, mean - width), min(1, mean + width)
