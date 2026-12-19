"""Held-out risk calibration, kept separate from a metric's official equation."""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable
from uuid import UUID

from pydantic import Field, model_validator

from app.core.evals.decisions.schema import Contract, Probability


class Calibration(Contract):
    """A reviewed, versioned reliability curve for one exact question bundle."""

    revision: str = Field(min_length=1)
    bundle_revision: str
    metric_name: str
    upper_bounds: tuple[Probability, ...]
    failure_rates: tuple[Probability, ...]

    @model_validator(mode="after")
    def validate_curve(self):
        """Require ordered nonempty bins covering the entire score range."""
        if (
            len(self.upper_bounds) != len(self.failure_rates)
            or not self.upper_bounds
            or self.upper_bounds[-1] != 1
            or tuple(sorted(set(self.upper_bounds))) != self.upper_bounds
        ):
            raise ValueError("Invalid calibration bins.")
        return self

    def risk(self, name: str, bundle_revision: str, score: float) -> float | None:
        """Decline calibration across incompatible recipes or revisions."""
        if name != self.metric_name or bundle_revision != self.bundle_revision or not 0 <= score <= 1:
            return None
        return self.failure_rates[bisect_left(self.upper_bounds, score)]


def fit_curve(
    rows: Iterable[tuple[str, float, bool, float]],
    *,
    metric_name: str,
    bundle_revision: str,
    revision: str,
    upper_bounds: tuple[float, ...],
    minimum_clusters: int,
) -> Calibration:
    """Form a candidate using only independent fit cases and inverse sampling weights.

    The caller chooses and freezes bins and required support before opening the
    holdout. A single cluster with many repeated turns never satisfies support.
    """
    if minimum_clusters < 2:
        raise ValueError("Require independent support for every bin.")
    template = Calibration(
        metric_name=metric_name,
        bundle_revision=bundle_revision,
        revision=revision,
        upper_bounds=upper_bounds,
        failure_rates=(0.0,) * len(upper_bounds),
    )
    weights = [defaultdict(float) for _ in upper_bounds]
    failures = [0.0] * len(upper_bounds)
    for cluster, score, failed, weight in rows:
        if not cluster or not 0 <= score <= 1 or not 0 < weight < float("inf") or not isinstance(failed, bool):
            raise ValueError("Invalid calibration observation.")
        i = bisect_left(upper_bounds, score)
        weights[i][cluster] += weight
        failures[i] += weight * failed
    rates = []
    for group, positive in zip(weights, failures, strict=True):
        total = sum(group.values())
        if not group or total**2 / sum(w * w for w in group.values()) < minimum_clusters:
            raise ValueError("Insufficient effective independent clusters for a calibration bin.")
        rates.append(positive / total)
    return Calibration.model_validate({**template.model_dump(), "failure_rates": tuple(rates)})


class ApprovedCalibration(Calibration):
    """Operator-reviewed curve restricted to the measured population and model.

    A missing provider revision matches only responses without a revision.
    Bundle hashes bind the model, extractor, epoch and ordered questions.
    """

    project_id: UUID
    workflow: str = Field(min_length=1, max_length=512)
    environment: str | None
    provider_revision: str | None
    revision: str = Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")
    bundle_revision: str = Field(pattern=r"^[0-9a-f]{64}$")

    @property
    def cohort(self) -> tuple:
        """Return an unambiguous, exact deployment key."""
        return (
            self.project_id,
            self.workflow,
            self.environment,
            self.bundle_revision,
            self.provider_revision,
            self.metric_name,
        )


def evaluate_labels(labels: Iterable[tuple[float | None, bool, float]], threshold: float) -> dict:
    """Compute sample-weighted holdout metrics, including abstentions in recall and coverage."""
    if not 0 <= threshold <= 1:
        raise ValueError("Invalid risk threshold.")
    tp = fp = positive = assessed = total = loss = 0.0
    for risk, failed, weight in labels:
        if not 0 < weight < float("inf") or (risk is not None and not 0 <= risk <= 1):
            raise ValueError("Invalid label weight or risk.")
        total += weight
        positive += weight * failed
        if risk is None:
            continue
        assessed += weight
        loss += weight * (risk - int(failed)) ** 2
        if risk >= threshold:
            tp += weight * failed
            fp += weight * (not failed)
    return {
        "precision": tp / (tp + fp) if tp + fp else None,
        "recall": tp / positive if positive else None,
        "coverage": assessed / total if total else None,
        "brier": loss / assessed if assessed else None,
        "flags": tp + fp,
    }
