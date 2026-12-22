"""Offline matched canaries for Miner. No model, database, ledger or customer input.

Emit the synthetic request bodies only on demand. For a separately authorized
application-level canary, ingest direct Gemini receipts keyed by the request
fingerprints. This program deliberately has no credential or dispatch path.
"""

from __future__ import annotations

import argparse
import json
import math
from array import array
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from app.core.evals.decisions.schema import Bundle
from app.core.evals.decisions.scoring import pack, score_bundle, unpack
from app.core.evals.metrics.system_one.metric import RECIPES, canonical
from app.core.evals.metrics.system_one.schema import Projection
from app.core.traces.entities import Span, Trace
from app.core.miner.evidence import project_evidence
from app.core.miner.policy import Policy
from app.infrastructure.llm.decisions import normalize_provider_response, provider_questions
from app.infrastructure.llm.providers import resolve_model_string
from app.registry.settings import settings
from tests.benchmarks.gallery import journey

PROJECT = UUID("2fc7e3e7-143d-4ef0-998d-b0770f172a32")
EPOCH = datetime(2026, 12, 18, tzinfo=UTC)
# Keep the IDs fixed, including matching good and bad cases across workflows.
TRACE_CASES = (0, 1, 2, 3, 4, 7, 11, 28, 65, 82, 104, 338)
SESSION_STARTS = (0, 100)


@dataclass(frozen=True)
class Frame:
    """One production bundle or a same-evidence single-metric control."""

    case: str
    source: str
    state: str
    bundle: Bundle
    tool_match: float | None

    @property
    def body(self):
        """Preserve direct Gemini fixture IDs using the worker's System One question map."""
        return {
            "model": self.bundle.model.removeprefix("gemini/"),
            "input": [{"type": "text", "text": self.state}],
            "questions": provider_questions(self.bundle),
        }

    @property
    def key(self):
        """Reject old observations submitted for a changed model or evidence projection."""
        return sha256(canonical([self.case, self.source, self.bundle.revision, self.body]).encode()).hexdigest()


def _add_frames(frames: list[Frame], case: str, turns: list[Trace], projection: Projection) -> None:
    bundle = projection.bundle
    if not bundle:
        return
    source = sha256(canonical([t.model_dump(mode="json") for t in turns]).encode()).hexdigest()
    frames.append(Frame(case, source, projection.state, bundle, projection.tool_match))
    if len(bundle.recipes) > 1:
        for recipe in bundle.recipes:
            single = bundle.model_copy(update={"recipes": (recipe,)})
            frames.append(
                Frame(f"{case}/{recipe.metric_name}", source, projection.state, single, projection.tool_match)
            )


def custom_records() -> list[Trace]:
    """A short summary workflow with declared plans, a correction and no customer input."""
    turns = []
    for i, (text, answer) in enumerate(
        (
            ("Summarize: rail service resumes on Friday.", "Trains resume Friday."),
            ("Summarize: trains now resume on Monday.", "Trains resume Friday."),
        )
    ):
        start = EPOCH + timedelta(minutes=i)
        trace_id = UUID(int=1 + i)
        turns.append(
            Trace(
                trace_id=trace_id,
                project_id=PROJECT,
                name="summarize",
                status="COMPLETED",
                session_id="rail",
                input=text,
                output=answer,
                started_at=start,
                ended_at=start + timedelta(seconds=4),
                metadata={
                    "miner.terminal": True,
                    "miner.plan": ["Verify service", "Summarize"],
                    "miner.available_tools": {"verify": "Check service"},
                    "miner.expected_tools": ["verify"],
                },
                spans=[
                    Span(
                        span_id=UUID(int=100 + 10 * i + j),
                        trace_id=trace_id,
                        kind=kind,
                        name=name,
                        input=request,
                        output=result,
                        status="OK",
                        started_at=start + timedelta(seconds=j),
                    )
                    for j, (kind, name, request, result) in enumerate(
                        (
                            ("RETRIEVER", "docs", None, [text]),
                            ("TOOL", "verify", {"line": "A"}, "OK"),
                            ("LLM", "write", "internal prompt", "hidden draft"),
                        )
                    )
                ],
            )
        )
    return turns


def custom_panel() -> tuple[list[Frame], dict]:
    """Compare all Custom checks in shared and isolated requests with identical inputs."""
    records = custom_records()
    policy = Policy(cap=3, mode="custom", metrics=tuple(RECIPES))
    frames = []
    usage = {}
    for kind, samples in (("trace", [[r] for r in records]), ("session", [records])):
        reasons = Counter()
        demand = []
        shapes = set()
        for i, turns in enumerate(samples):
            projection = project_evidence(
                turns,
                kind,
                policy,
                model=resolve_model_string(settings.EVAL_DECISION_MODEL),
                secret="synthetic-canary-identifier-only!",
                trace_budget=settings.MINER_TRACE_TOKENS,
                session_budget=settings.MINER_SESSION_TOKENS,
            ).projection
            reasons.update(projection.skipped.values())
            if projection.bundle:
                demand.append(projection.estimated_tokens)
                shapes.add(projection.bundle.revision)
                _add_frames(frames, f"{kind}-{i}", turns, projection)
        usage[kind] = dict(
            projected=len(demand),
            bundle_shapes=len(shapes),
            omissions=dict(reasons),
            estimated_envelope=distribution(demand),
        )
    return frames, usage


def panel() -> tuple[list[Frame], dict]:
    """Run 500 traces and 100 settled sessions through real evidence extraction."""
    records = [journey(PROJECT, i, 500, EPOCH) for i in range(500)]
    frames = []
    policy = Policy(cap=600, trust_session_close=True)
    usage = {}
    for kind, step, chosen in (("trace", 1, TRACE_CASES), ("session", 5, SESSION_STARTS)):
        demand = []
        reasons = Counter()
        bundles = Counter()
        for i in range(0, len(records), step):
            turns = records[i : i + step]
            projection = project_evidence(
                turns,
                kind,
                policy,
                model=resolve_model_string(settings.EVAL_DECISION_MODEL),
                secret="synthetic-canary-identifier-only!",
                trace_budget=settings.MINER_TRACE_TOKENS,
                session_budget=settings.MINER_SESSION_TOKENS,
            ).projection
            if not projection.bundle:
                reasons["no applicable checks"] += 1
                continue
            bundle = projection.bundle
            if "input budget exceeded" in projection.skipped.values():
                reasons["partial budget"] += 1
            demand.append(projection.estimated_tokens)
            bundles[bundle.revision] += 1
            if i not in chosen:
                continue
            _add_frames(frames, f"{kind}-{i}", turns, projection)
        usage[kind] = dict(
            projected=len(demand),
            bundle_shapes=len(bundles),
            omissions=dict(reasons),
            estimated_envelope=distribution(demand),
        )
    if sum("/" not in f.case for f in frames) != len(TRACE_CASES) + len(SESSION_STARTS):
        raise ValueError("A pinned case is no longer assessable. Review the configuration and panel.")
    return frames, usage


def distribution(measures: list[int]) -> dict:
    """Keep conservative admission units separate from observed input tokens."""
    values = sorted(measures)
    return dict(
        mean=round(sum(values) / len(values), 2) if values else None,
        p95=values[math.ceil(len(values) * 0.95) - 1] if values else None,
        maximum=max(values, default=None),
        histogram_lower_bound={
            str(a): sum(a <= v < b for v in values)
            for a, b in zip((0, 1000, 2000, 4000, 8000, 12000), (1000, 2000, 4000, 8000, 12000, math.inf), strict=True)
        },
    )


def observe(frames: list[Frame], receipts: dict) -> dict:
    """Validate direct receipts and score at the same float precision as publication."""
    if not isinstance(receipts, dict) or {f.key for f in frames} != receipts.keys():
        raise ValueError("Missing, extra or mismatched canary receipts.")
    cases = {}
    for f in frames:
        result = normalize_provider_response(f.bundle, receipts[f.key])
        slots = array("f", pack(f.bundle, result.answers)).tolist()
        match = array("f", [f.tool_match])[0] if f.tool_match is not None else None
        verdicts = score_bundle(f.bundle, unpack(f.bundle, slots), {}, tool_match=match)
        cases[f.case] = dict(
            source=f.source,
            request=f.key,
            bundle=f.bundle.revision,
            model=result.model,
            provider_revision=result.model_revision,
            price=result.price_revision,
            evidence=sha256(f.state.encode()).hexdigest(),
            tokens=result.input_tokens,
            cost_nano_usd=result.cost_nano_usd,
            checks={k: {"score": v.score, "passed": v.passed} for k, v in verdicts.items()},
        )
    return cases


def differences(pairs) -> dict:
    """Measure signed disagreements and absolute shifts on the matched cases."""
    changes = defaultdict(list)
    for a, b in pairs:
        if a["source"] != b["source"]:
            raise ValueError("Source panel changed. Freeze matching executions before comparison.")
        for name in a["checks"].keys() | b["checks"].keys():
            left = a["checks"].get(name, {})
            right = b["checks"].get(name, {})
            if left.get("score") is None or right.get("score") is None:
                changes[name].append((None, None))
            else:
                changes[name].append((abs(left["score"] - right["score"]), int(left["passed"]) - int(right["passed"])))
    summary = {}
    for k, values in sorted(changes.items()):
        deltas = [d for d, _ in values if d is not None]
        summary[k] = dict(
            matched=len(deltas),
            unmatched=len(values) - len(deltas),
            new_flags=sum(sign == 1 for _, sign in values),
            removed_flags=sum(sign == -1 for _, sign in values),
            max_abs_delta=max(deltas, default=None),
        )
    return summary


def report(cases: dict, baseline: dict | None = None) -> dict:
    """Compare same-input isolated decisions to bundled ones, then to an earlier run."""
    bundled = {k: v for k, v in cases.items() if "/" not in k}
    controls = []
    for case, v in cases.items():
        if "/" in case:
            name, metric = case.split("/")
            combined = bundled[name]
            if v["evidence"] != combined["evidence"]:
                raise ValueError("Isolated check used different evidence.")
            controls.append((v, {**combined, "checks": {metric: combined["checks"][metric]}}))
    stats = dict(
        bundled_input_tokens=distribution([v["tokens"] for v in bundled.values()]),
        controls_input_tokens=distribution([v["tokens"] for v, _ in controls]),
        total_cost_nano_usd=sum(v["cost_nano_usd"] for v in cases.values()),
        isolated_to_bundle=differences(controls),
    )
    if baseline is not None:
        previous = {k: v for k, v in baseline.items() if "/" not in k}
        if previous.keys() != bundled.keys():
            raise ValueError("Baseline panel membership changed.")
        stats["baseline_to_candidate"] = differences((previous[k], v) for k, v in bundled.items())
        for field in ("bundle", "evidence", "provider_revision", "model", "price"):
            stats["changed_" + field] = sum(previous[k][field] != v[field] for k, v in bundled.items())
    return stats


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate JSON key in canary input.")
    return data


def main():
    """Reject incomplete observations and never overwrite an existing frozen panel."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--custom", action="store_true", help="Select the full Custom catalog instead of Automatic.")
    parser.add_argument("--requests", type=Path)
    parser.add_argument("--receipts", type=Path)
    parser.add_argument("--save", type=Path)
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    if (args.save or args.baseline) and not args.receipts:
        parser.error("A baseline comparison or saved observations requires --receipts")
    frames, usage = custom_panel() if args.custom else panel()
    output = {"synthetic": True, "sent": 0, "prospective_requests": len(frames), "admission": usage}
    if args.requests:
        with args.requests.open("x", encoding="utf8") as out:
            json.dump({f.key: f.body for f in frames}, out, ensure_ascii=False)
    if args.receipts:
        cases = observe(frames, json.loads(args.receipts.read_text(), object_pairs_hook=_unique))
        earlier = json.loads(args.baseline.read_text(), object_pairs_hook=_unique) if args.baseline else None
        output["supplied_receipts"] = report(cases, earlier)
        if args.save:
            with args.save.open("x", encoding="utf8") as out:
                json.dump(cases, out, allow_nan=False)
    print(json.dumps(output, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
