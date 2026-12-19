"""Evidence availability and coverage for a single decision projection."""

from dataclasses import dataclass

from app.core.evals.decisions.schema import Bundle


@dataclass(frozen=True, slots=True)
class Projection:
    """Transient outbound state. Only the manifest and digest may be persisted."""

    bundle: Bundle | None
    state: str
    skipped: dict[str, str]
    estimated_tokens: int
    tool_match: float | None
