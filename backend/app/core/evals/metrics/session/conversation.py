"""Visible conversation turns reconstructed from session traces."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, TypedDict

from app.core.evals.metrics.base import MissingEvidenceError
from app.core.evals.metrics.utils import message_text
from app.registry.constants import TraceStatus

if TYPE_CHECKING:
    from app.core.traces.entities import Trace


class ConversationTurn(TypedDict):
    """One user or assistant message in judge order."""

    role: Literal["user", "assistant"]
    content: str


def conversation_turns(traces: list[Trace]) -> list[ConversationTurn]:
    """Read each finished task trace's newest request and visible reply in time order."""
    turns: list[ConversationTurn] = []
    for trace in sorted(traces, key=lambda trace: trace.started_at):
        if trace.status not in (TraceStatus.COMPLETED, TraceStatus.ERROR):
            continue
        reflect = trace.metadata.get("pandaprobe.reflect")
        if isinstance(reflect, dict) and reflect.get("role", "task") != "task":
            continue

        user = message_text(trace.input, "user")
        if not user.strip():
            continue
        turns.append({"role": "user", "content": user})

        assistant = message_text(trace.output, "assistant")
        if assistant.strip():
            turns.append({"role": "assistant", "content": assistant})

    if not any(turn["role"] == "assistant" for turn in turns):
        raise MissingEvidenceError(["conversation_turns"])
    return turns


SAMPLE_TURNS: list[ConversationTurn] = [
    {"role": "user", "content": "My budget is $500. Can you suggest a hotel and check parking?"},
    {"role": "assistant", "content": "The River Hotel costs $450."},
    {"role": "user", "content": "Is parking included?"},
    {"role": "assistant", "content": "I haven't confirmed parking yet."},
]
