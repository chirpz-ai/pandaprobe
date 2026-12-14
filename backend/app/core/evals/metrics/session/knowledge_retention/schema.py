"""Structured judge responses for knowledge retention."""

from typing import Literal

from pydantic import BaseModel, ConfigDict


class Knowledge(BaseModel):
    """Facts explicitly provided in one user turn."""

    data: dict[str, str | list[str]] | None = None
    model_config = ConfigDict(extra="forbid")


class KnowledgeRetentionVerdict(BaseModel):
    """Whether a reply forgot or contradicted a known fact."""

    verdict: Literal["yes", "no"]
    reason: str | None = None
    model_config = ConfigDict(extra="forbid")


class KnowledgeRetentionScoreReason(BaseModel):
    """Explanation of the knowledge retention score."""

    reason: str
    model_config = ConfigDict(extra="forbid")
