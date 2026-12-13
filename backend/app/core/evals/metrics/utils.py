"""Shared utilities for evaluation metrics."""

from __future__ import annotations

import json
import textwrap
from typing import TYPE_CHECKING, Literal

from app.core.evals.metrics.base import MissingEvidenceError
from app.registry.constants import SpanKind, SpanStatusCode

if TYPE_CHECKING:
    from app.core.traces.entities import Trace

TRACE_FORMAT_GUIDANCE = (
    "In a PandaProbe trace, the top-level input is the user's request. The spans list records the "
    "execution. Each span's kind identifies its type, parent_span_id links it to its parent, and "
    "started_at gives its start time. Read recorded reasoning from span content and metadata."
)

#: Reflect rule and memory operations are neutral; task-directed mistakes remain assessable.
REFLECT_TOOL_GUIDANCE = textwrap.dedent("""\
    PandaProbe Reflect is optional. When present, `reflect_bash` (or
    `mcp__pandaprobe_reflect__reflect_bash`) may read guidance or manage an
    isolated memory filesystem. Treat these Reflect rule and memory operations
    as neutral: no credit or penalty for their presence, absence, frequency,
    or cost. Judge task actions and outcomes normally; using these tools for
    a task action does not exempt mistakes.
""")


def to_text(value: object) -> str:
    """Serialize a trace input/output value to a plain string."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, default=str)


def message_text(value: object, role: Literal["user", "assistant"]) -> str:
    """Read visible text from the last message for a role or serialize a raw payload."""
    if not isinstance(value, dict) or not isinstance(messages := value.get("messages"), list):
        return to_text(value)

    roles = ("user", "human") if role == "user" else ("assistant", "ai")
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") not in roles:
            continue
        content = message.get("content")
        if not isinstance(content, list):
            content_text = to_text(content)
            content = [content_text] if content_text else []

        text_parts = []
        for part in content:
            text = part
            if isinstance(part, dict):
                part_type = part.get("type")
                if part_type in (None, "text"):
                    text = part.get("text")
                elif part_type == "refusal" and role == "assistant":
                    text = part.get("refusal")
            if isinstance(text, str):
                text_parts.append(text)
        if role == "assistant":
            refusal = message.get("refusal")
            if refusal is None and isinstance(additional_kwargs := message.get("additional_kwargs"), dict):
                refusal = additional_kwargs.get("refusal")
            if isinstance(refusal, str) and refusal:
                text_parts.append(refusal)
        return "\n".join(text_parts)
    return ""


def retrieval_context(trace: Trace) -> list[str] | None:
    """Extract ordered chunks, returning None when no retriever result was recorded."""
    documents: list[str] | None = None
    for span in sorted(trace.spans, key=lambda span: span.started_at):
        if span.kind != SpanKind.RETRIEVER or span.status == SpanStatusCode.ERROR:
            continue
        output = span.output
        if isinstance(output, dict) and "documents" in output:
            output = output["documents"]
        results = output if isinstance(output, list) else [output]
        chunks = [document for document in results if document is not None]
        if results and not chunks:
            continue
        if documents is None:
            documents = []
        for document in chunks:
            if isinstance(document, dict):
                document = next(
                    (
                        document[key]
                        for key in ("page_content", "text", "content")
                        if isinstance(document.get(key), str)
                    ),
                    document,
                )
            documents.append(to_text(document))
    return documents


def require_evidence(**fields: str | list[str] | None) -> None:
    """Reject absent fields and blank text, allowing explicitly empty retrieval results."""
    missing = [
        name for name, value in fields.items() if value is None or (isinstance(value, str) and not value.strip())
    ]
    if missing:
        raise MissingEvidenceError(missing)
