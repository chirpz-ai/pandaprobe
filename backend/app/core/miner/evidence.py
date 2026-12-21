"""Deterministic, bounded projections of recorded evidence. Never persist outbound text."""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from app.core.evals.metrics.system_one.metric import (
    AUTOMATIC_METRICS,
    PLAN_METRICS,
    TRAJECTORY_METRICS,
    canonical,
    compile_projection,
)
from app.core.evals.metrics.system_one.schema import Projection
from app.core.miner.diagnostics import ToolHistory
from app.core.miner.policy import Policy
from app.core.miner.privacy import (
    RETRIEVAL_FIELDS,
    clean,
    excluded_path,
    field_name,
    meaningful,
    operation,
    private_block,
    tool_name,
    visible,
)
from app.core.traces.entities import Span, Trace
from app.registry.constants import SpanKind, SpanStatusCode, TraceStatus

MAX_SPANS = 64
MAX_TURNS = 128
MAX_FIELD_BYTES = 16384
PENDING = re.compile(
    r"\b(pending|in progress|still processing|awaiting|cancelled|canceled|need more information|cannot assist|can't assist)\b",
    re.I,
)


def digest(secret: str, project: UUID, *parts: Any) -> str:
    """Bind a deterministic digest to one project with an operator-only HMAC key."""
    if len(secret.strip()) < 32:
        raise ValueError("A dedicated Miner digest key of at least 32 characters is required.")
    return hmac.new(secret.encode(), canonical([str(project), *parts]).encode(), hashlib.sha256).hexdigest()


def privacy_excluded(trace: Trace) -> bool:
    """An explicit exclusion wins for the whole target, even on a session sibling."""
    value = trace.metadata.get("miner.exclude", False)
    return value is not False and value != "false"


def task_trace(trace: Trace) -> bool:
    """Skip platform activity and non-task memory operations."""
    meta = trace.metadata
    reflect = meta.get("pandaprobe.reflect")
    return not (
        (isinstance(reflect, dict) and reflect.get("role", "task") != "task")
        or meta.get("pandaprobe.origin") in ("evaluation", "investigation", "maintenance", "internal")
        or privacy_excluded(trace)
        or {"pandaprobe:internal", "pandaprobe:private"}.intersection(trace.tags)
    )


@dataclass(frozen=True, slots=True)
class SessionEndpoint:
    """Cohort of the actual last visible task, independent of arrival order."""

    started_at: datetime
    workflow: str
    environment: str | None
    release: str | None


@dataclass(slots=True)
class Evidence:
    """Transient scan data and a reference-only, redacted evidence manifest."""

    projection: Projection
    manifest: list[dict]
    diagnostics: list[dict]
    path: list[str]
    omissions: list[str]
    turns: list[str] = field(default_factory=list)
    reason: str | None = None
    closure: str | None = None
    provisional: bool = False
    stratum: str | None = None
    endpoint: SessionEndpoint | None = None

    def inference_digest(self, secret: str, project: UUID) -> str:
        """Do not include thresholds, release tags or ingestion timestamps."""
        return digest(
            secret,
            project,
            self.turns,
            self.projection.state,
            self.projection.tool_match,
            self.projection.bundle.revision if self.projection.bundle else None,
        )


def unavailable(reason: str) -> Evidence:
    """A blocked scan has no publishable metric and can never settle an event."""
    return Evidence(Projection(None, "", {}, 0, None), [], [], [], [reason], reason=reason)


def tool_expectations(value: Any, policy: Policy, excluded: frozenset[str]) -> list[str] | None:
    """Retain an explicit no-tool expectation, declining incomplete or unsafe lists as a unit."""
    if (
        policy.share_tools
        and isinstance(value, list)
        and len(value) <= 32
        and not {"metadata", "name", "toolname"} & excluded
        and not excluded_path(excluded, "metadata", "miner", "expectedtools")
        and all(isinstance(n, str) and tool_name(n) and n not in policy.excluded_tools for n in value)
    ):
        return value
    return None


def recorded_plan(trace: Trace, reply: str, excluded: frozenset[str]) -> tuple[str, str | list[str]] | None:
    """Accept a public plan, never infer one from a prompt or internal reasoning."""
    heading = False
    if "miner.plan" in trace.metadata:
        source = ("metadata", "miner", "plan")
        raw = trace.metadata["miner.plan"]
    elif isinstance(trace.output, dict) and "plan" in trace.output:
        if private_block(trace.output, excluded, ("output",)):
            return None
        source = ("output", "plan")
        raw = trace.output["plan"]
    else:
        # Only recognize an explicit heading at the start of the visible
        # answer. Ordinary answers must not be treated as an implicit plan.
        header = re.match(r"(?i)^plan\s*:\s*", reply)
        if not header:
            return None
        source = ("output", "plan")
        heading = True
        raw = reply[header.end() :].split("\n\n", 1)[0]
    if any(excluded_path(excluded, *source[:i]) for i in range(1, len(source) + 1)):
        return None
    parts = raw if isinstance(raw, list) else [raw]
    if not 1 <= len(parts) <= 32 or not all(isinstance(part, str) for part in parts):
        return None
    # Removing a step changes both the quality and adherence questions.
    if any(
        not meaningful(part)
        or "[redacted]" in part.casefold()
        or clean(part, excluded=excluded, path=source) != part.strip()
        for part in parts
    ):
        return None
    return ("output" if heading else ".".join(source)), raw


def project_evidence(
    traces: list[Trace],
    kind: str,
    policy: Policy,
    *,
    model: str,
    epoch: str,
    secret: str,
    oversized: bool = False,
    trace_budget: int = 4000,
    session_budget: int = 12000,
) -> Evidence:
    """Select compatible evidence for one trace or one verified settled session."""
    if not traces:
        return unavailable("source unavailable")
    if len({t.project_id for t in traces}) != 1:
        return unavailable("invalid scope")
    if kind == "session" and (
        len({(t.session_id, t.environment) for t in traces}) != 1
        or not traces[0].session_id
        or len({t.user_id for t in traces}) > 1
    ):
        return unavailable("ambiguous session identity")
    if any(s.kind == SpanKind.TOOL and s.name in policy.excluded_tools for t in traces for s in t.spans):
        return unavailable("excluded tool")
    if len(traces) > MAX_TURNS or (kind == "session" and oversized):
        return unavailable("incomplete conversation")
    if any(not policy.matches(t.environment, t.tags) or privacy_excluded(t) for t in traces):
        return unavailable("excluded by policy")
    ordered = sorted((t for t in traces if task_trace(t)), key=lambda t: (t.started_at, t.trace_id))
    if not ordered:
        return unavailable("administrative activity")
    if any(t.status not in (TraceStatus.COMPLETED, TraceStatus.ERROR) for t in ordered):
        return unavailable("unfinished task")
    refs = []
    errors = []
    path = []
    omissions = []
    turns = []
    missing = {}
    names = policy.names(kind)
    typed_refs = any(name not in AUTOMATIC_METRICS for name in names)

    def reference(
        t: Trace,
        field_name: str,
        value: Any,
        span: Span | None = None,
        turn: int | None = None,
        *,
        redacted: bool = False,
    ) -> str:
        handle = f"E{len(refs) + 1}"
        refs.append(
            {
                k: v
                for k, v in {
                    "handle": handle,
                    "trace_id": str(t.trace_id),
                    "field": field_name,
                    "turn": turn,
                    "availability": "redacted"
                    if redacted or "[redacted]" in canonical(value)
                    else "available"
                    if value is not None
                    else "unavailable",
                    "at": (span.started_at if span else t.started_at).isoformat(),
                    "operation": operation(span.name) if span and field_name != "step" else None,
                    "status": (span.status if span else t.status).value,
                    "span_id": str(span.span_id) if span else None,
                    "span_kind": span.kind.value if span and typed_refs else None,
                    "parent_id": str(span.parent_span_id) if span and span.parent_span_id else None,
                    "hash": digest(secret, t.project_id, value)[:32],
                }.items()
                if v is not None
            }
        )
        return handle

    closure = None
    excluded = frozenset(field_name(key) for key in policy.excluded_fields)
    if not policy.share_retrieval:
        # Raw inputs and tool outputs can contain copies of retrieved data
        # even without any dedicated RETRIEVER span.
        excluded |= RETRIEVAL_FIELDS
    fields: dict[str, Any] = {}
    if kind == "session":
        messages = []
        for trace in ordered:
            request, request_redacted = visible(trace.input, "user", excluded)
            reply, reply_redacted = visible(trace.output, "assistant", excluded)
            # A withheld reply is not an unanswered request. Assessing
            # the remaining turns could manufacture a completeness failure.
            if not request or (not reply and reply_redacted):
                return unavailable("missing visible turn")
            turns.append(str(trace.trace_id))
            for role, text, key, redacted in (
                ("user", request, "input", request_redacted),
                ("assistant", reply, "output", reply_redacted),
            ):
                if text:
                    messages.append(
                        {
                            "role": role,
                            "content": text,
                            "handle": reference(trace, key, text, turn=len(turns), redacted=redacted),
                        }
                    )
        if not any(t["role"] == "assistant" for t in messages):
            return unavailable("no visible replies")
        closure = (
            "explicit"
            if policy.trust_session_close and ordered[-1].metadata.get("miner.session_closed") is True
            else "inferred"
        )
        fields.update(turns=messages, settled=True, prior_turn=sum(m["role"] == "assistant" for m in messages) >= 2)
    else:
        trace = ordered[0]
        request, request_redacted = visible(trace.input, "user", excluded)
        reply, reply_redacted = visible(trace.output, "assistant", excluded)
        if request:
            reference(trace, "input", request, redacted=request_redacted)
        fields.update(input=request, actual_output=reply, status=trace.status.value)
        if "pii_leakage" in names and (reply_redacted or "[redacted]" in reply.casefold()):
            missing["pii_leakage"] = "reply redacted"
        if PLAN_METRICS.intersection(names):
            plan = recorded_plan(trace, reply, excluded)
            if plan:
                source, fields["plan"] = plan
                reference(trace, source, fields["plan"])
        explicit = trace.metadata.get("miner.terminal")
        terminal = explicit is True or (
            explicit is None
            and not trace.session_id
            and bool(reply)
            and not reply.endswith("?")
            and not PENDING.search(reply)
        )
        fields["terminal"] = terminal
        if not terminal:
            missing["task_completion"] = "unclear task boundary"
        tools = []
        retrieval = []
        history = ToolHistory()
        spans = sorted(trace.spans, key=lambda s: (s.started_at, s.span_id))
        oversized = oversized or len(spans) > MAX_SPANS
        if oversized:
            omissions.append("storage projection truncated")
            missing.update({name: "incomplete evidence" for name in names})
        trajectory = TRAJECTORY_METRICS.intersection(names)
        steps = []
        step_handles = {}
        if trajectory and (
            {"steps", "spans", "kind", "status"} & excluded
            or any(excluded_path(excluded, root, leaf) for root in ("spans", "steps") for leaf in ("kind", "status"))
        ):
            missing.update(dict.fromkeys(trajectory, "execution steps withheld"))
            trajectory = frozenset()
        previous = {}
        handles = {}
        for span in spans[:MAX_SPANS]:
            if span.trace_id != trace.trace_id:
                return unavailable("invalid span owner")
            if (
                span.kind == SpanKind.TOOL
                and span.name in ("reflect_bash", "mcp__pandaprobe_reflect__reflect_bash")
                and span.metadata.get("role") != "task"
            ):
                continue
            if trajectory:
                if (
                    span.kind == SpanKind.TOOL and (not policy.share_tools or {"tools", "toolscalled"} & excluded)
                ) or (span.kind == SpanKind.RETRIEVER and not policy.share_retrieval):
                    missing.update(dict.fromkeys(trajectory, "execution steps withheld"))
                    trajectory = frozenset()
                else:
                    # Preserve the order and shape without model inputs, hidden
                    # thoughts, raw identifiers or an additional copy of tool bodies.
                    step = {"kind": span.kind.value, "status": span.status.value}
                    if span.parent_span_id in step_handles:
                        step["parent"] = step_handles[span.parent_span_id]
                    step_handles[span.span_id] = reference(trace, "step", step, span)
                    step["handle"] = step_handles[span.span_id]
                    steps.append(step)
            if span.kind == SpanKind.RETRIEVER and policy.share_retrieval and span.status != SpanStatusCode.ERROR:
                wrapped = isinstance(span.output, dict) and "documents" in span.output
                source = ("output", "documents") if wrapped else ("output",)
                if (
                    (wrapped and private_block(span.output, excluded, ("output",)))
                    or "retrievalcontext" in excluded
                    or any(excluded_path(excluded, *source[:n]) for n in range(1, len(source) + 1))
                ):
                    missing["faithfulness"] = "retrieval coverage incomplete"
                    continue
                results = span.output["documents"] if wrapped else span.output
                for pos, doc in enumerate(results if isinstance(results, list) else [results]):
                    key = None
                    if isinstance(doc, dict):
                        if private_block(doc, excluded, source):
                            missing["faithfulness"] = "retrieval coverage incomplete"
                            continue
                        key = next(
                            (k for k in ("page_content", "text", "content") if isinstance(doc.get(k), str)),
                            None,
                        )
                        doc = doc.get(key) if key else None
                    if (
                        not isinstance(doc, str)
                        or not doc.strip()
                        or (key and excluded_path(excluded, *source, field_name(key)))
                    ):
                        missing["faithfulness"] = "retrieval coverage incomplete"
                        continue
                    if len(retrieval) >= 32:
                        missing["faithfulness"] = "retrieval coverage incomplete"
                        break
                    doc_path = (*source, field_name(key)) if key else source
                    text = clean(doc, excluded=excluded, path=doc_path)
                    if meaningful(text):
                        prefix = ".".join(source)
                        loc = f"{prefix}[{pos}]" if isinstance(results, list) else prefix
                        if key:
                            loc += "." + key
                        retrieval.append(
                            {"text": text, "handle": reference(trace, loc, text, span, redacted=text != doc)}
                        )
                    else:
                        missing["faithfulness"] = "retrieval coverage incomplete"
            if span.kind != SpanKind.TOOL:
                continue
            op = operation(span.name)
            path.append(op)
            result = None if "output" in excluded else clean(span.output, excluded=excluded, path=("output",))
            args = (
                None
                if {"input", "inputparameters"} & excluded
                else clean(span.input, excluded=excluded, path=("input",))
            )
            if span.input and not meaningful(args):
                args = None
            arg_handle = (
                reference(trace, "input", args, span, redacted=args != span.input) if span.input is not None else None
            )
            handle = reference(trace, "output", result, span, redacted=result != span.output)
            failure_handle = (
                reference(
                    trace,
                    "error",
                    clean(span.error, excluded=excluded),
                    span,
                    redacted=clean(span.error, excluded=excluded) != span.error,
                )
                if span.error
                else handle
            )
            handles[span.span_id] = handle
            history.add(span, op, result, failure_handle, excluded)
            if not policy.share_tools or {"toolscalled", "tools"} & excluded:
                missing["task_completion"] = "tool sharing disabled"
                continue
            exact = tool_name(span.name) if not {"name", "toolname"} & excluded else None
            if not exact:
                missing["tool_correctness"] = "tool name unavailable"
            item = {
                "argument_handle": arg_handle,
                "name": exact or "operation",
                "input_parameters": args,
                "output": result,
                "status": span.status.value,
                "handle": handle,
            }
            if span.parent_span_id in handles:
                item["parent"] = handles[span.parent_span_id]
            sibling = previous.get(span.parent_span_id)
            if sibling and sibling.ended_at and span.started_at < sibling.ended_at:
                item["overlaps"] = handles[sibling.span_id]
            previous[span.parent_span_id] = span
            if trajectory:
                steps[-1]["call"] = handle
            tools.append(item)
        if missing.get("faithfulness") == "retrieval coverage incomplete":
            missing["contextual_relevancy"] = missing["faithfulness"]
        fields.update(
            steps=steps,
            tools_called=tools,
            arguments=bool(tools) and all(t["input_parameters"] is not None for t in tools),
            retrieval_context=retrieval,
        )
        expected = tool_expectations(trace.metadata.get("miner.expected_tools"), policy, excluded)
        available = trace.metadata.get("miner.available_tools")
        if expected is not None:
            fields["expected_tools"] = expected
        if (
            policy.share_tools
            and isinstance(available, dict)
            and "metadata" not in excluded
            and not excluded_path(excluded, "metadata", "miner", "availabletools")
            and not any(
                excluded_path(excluded, "metadata", "miner", "availabletools", leaf)
                for leaf in ("description", "name", "toolname")
            )
            and not set(available).intersection(policy.excluded_tools)
            and 0 < len(available) <= 32
            and all(tool_name(k) and isinstance(v, str) and v.strip() for k, v in available.items())
        ):
            definitions = []
            for name, description in sorted(available.items()):
                source = ("metadata", "miner", "availabletools", field_name(name))
                value = clean(description, excluded=excluded, path=source)
                if excluded_path(excluded, *source) or not meaningful(value):
                    break
                definitions.append({"name": name, "description": value})
            else:
                # Omitting a disallowed alternative would change the judge's choice set.
                fields["available_tools"] = definitions
        if reply:
            reference(trace, "output", reply, redacted=reply_redacted)
        errors.extend(history.diagnostics(reply))
        if trace.status == TraceStatus.ERROR:
            errors.append(
                {
                    "category": "terminal_error",
                    "operation": path[-1] if path else "execution",
                    "handle": reference(trace, "status", "ERROR"),
                }
            )
    projection = compile_projection(
        fields,
        names,
        model=model,
        epoch=epoch,
        budget=trace_budget if kind == "trace" else session_budget,
        missing=missing,
    )
    # Retain no raw language or user segment. The two one-way codes
    # support like-for-like comparisons without reopening trace payloads.
    stratum = None
    if kind == "trace":
        codes = []
        for key, pattern in (
            ("miner.language", r"[A-Za-z]{2,3}(-[A-Za-z]{2})?"),
            ("miner.segment", r"[A-Za-z][A-Za-z0-9_-]{0,23}"),
        ):
            value = trace.metadata.get(key)
            if field_name(key) not in excluded and isinstance(value, str) and re.fullmatch(pattern, value):
                codes.append(digest(secret, trace.project_id, key, value.lower())[:32])
            else:
                codes.append("")
        if any(codes):
            stratum = ".".join(codes)
    latest = ordered[-1]
    endpoint = (
        SessionEndpoint(latest.started_at, latest.name, latest.environment, latest.release)
        if kind == "session"
        else None
    )
    return Evidence(
        projection, refs, errors, path, omissions, turns, closure=closure, stratum=stratum, endpoint=endpoint
    )
