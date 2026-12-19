"""Typed single-target decisions. The provider never sets a verdict or a threshold."""

from __future__ import annotations

from typing import Annotated, Literal, Self
from unicodedata import category

from pydantic import BaseModel, ConfigDict, Field, model_validator

Probability = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]


class Contract(BaseModel):
    """Immutable validated value with no provider-specific extensions."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Question(Contract):
    """One independent weighted question in an ordered bundle."""

    instructions: str = Field(min_length=1, max_length=4096, pattern=r"\S")
    weight: float = Field(default=1, gt=0)


class Noul(Question):
    """Binary statement whose credit is the probability of yes."""

    type: Literal["noul"] = "noul"


class Score(Question):
    """Ordered rubric from the lowest to the highest achievable level."""

    type: Literal["score"] = "score"
    levels: tuple[str, ...] = Field(min_length=2, max_length=10)

    @model_validator(mode="after")
    def validate_levels(self) -> Self:
        """An ordinal position must name exactly one level."""
        if len(set(self.levels)) != len(self.levels) or not all(label.strip() for label in self.levels):
            raise ValueError("Expected unique, nonempty rubric levels.")
        return self


class Choice(Question):
    """Unordered labels with explicit credit or None for inapplicability."""

    type: Literal["choice"] = "choice"
    options: dict[str, Probability | None] = Field(min_length=2, max_length=255)
    # JSONB can reorder object keys. Persist positional order alongside the
    # credits so probability slots are stable across database round trips.
    order: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_options(self) -> Self:
        """Require at least one applicable answer and unambiguous labels."""
        # The Gemini endpoint accepts internal ASCII spaces, but rejects
        # other whitespace, controls and leading/trailing spaces. A Unicode
        # scalar takes at most four UTF-8 bytes (512 total at this bound).
        for key in self.options:
            if (
                not 1 <= len(key) <= 128
                or key.strip() != key
                or any(category(c) in {"Cc", "Cs"} or (c != " " and c.isspace()) for c in key)
            ):
                raise ValueError("Invalid choice option key.")
        if all(v is None for v in self.options.values()):
            raise ValueError("Expected named options with some applicable credit.")
        order = self.order or tuple(self.options)
        if len(order) != len(self.options) or set(order) != self.options.keys():
            raise ValueError("Choice order must name every option exactly once.")
        object.__setattr__(self, "order", order)
        object.__setattr__(self, "options", {key: self.options[key] for key in order})
        return self


TypedQuestion = Annotated[Noul | Score | Choice, Field(discriminator="type")]


class Answer(Contract):
    """Normalized distribution in question order. A Noul stores only P(yes)."""

    probabilities: tuple[Probability, ...] = Field(min_length=1)
    confidence: Probability
    reported_score: float | None = None


class DecisionResponse(Contract):
    """A complete physical response, including provider accounting."""

    answers: dict[str, Answer]
    model: str
    model_revision: str | None = None
    adapter: str
    input_tokens: int = Field(gt=0, strict=True)
    price_revision: str
    cost_nano_usd: int = Field(gt=0)


class Recipe(Contract):
    """A pinned built-in metric with its own independent score."""

    metric_name: str = Field(pattern=r"^[A-Za-z0-9_-]+$", max_length=61)
    scope: Literal["trace", "session"]
    template_revision: str
    requires: tuple[str, ...]
    questions: tuple[TypedQuestion, ...] = Field(min_length=1)
    threshold: Probability = 0.5
    direction: Literal["higher", "lower"] = "higher"
    eval_mode: Literal["system_one"] = "system_one"


class Bundle(Contract):
    """Stable slot dictionary shared by identical scans."""

    recipes: tuple[Recipe, ...] = Field(min_length=1)
    extractor: str
    model: str
    epoch: str

    @property
    def questions(self) -> dict[str, TypedQuestion]:
        """Namespace keys to avoid question collisions across metrics."""
        return {f"{recipe.metric_name}_q{i}": q for recipe in self.recipes for i, q in enumerate(recipe.questions)}

    @model_validator(mode="after")
    def validate_bundle(self) -> Self:
        """Reject duplicate recipes, mixed scopes and oversized requests."""
        if (
            len({r.metric_name for r in self.recipes}) != len(self.recipes)
            or len({r.scope for r in self.recipes}) != 1
        ):
            raise ValueError("A bundle requires distinct metrics for one scope.")
        if sum(len(r.questions) for r in self.recipes) > 1000:
            raise ValueError("Too many questions in one bundle.")
        if any(len(f"{r.metric_name}_q{len(r.questions) - 1}") > 64 for r in self.recipes):
            raise ValueError("Namespaced question key exceeds 64 characters.")
        return self

    @property
    def revision(self) -> str:
        """Digest ordered questions and field selection independently of threshold overrides."""
        from hashlib import sha256

        return sha256(self.model_dump_json().encode()).hexdigest()


class MetricVerdict(Contract):
    """Independent metric verdict. None indicates no applicable observation."""

    score: Probability | None
    threshold: Probability
    passed: bool | None
    compatibility_confidence: Probability
    contributions: tuple[Probability | None, ...]
    risk: Probability | None = None
    diagnostic_only: bool = False
