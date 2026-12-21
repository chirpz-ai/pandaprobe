"""Versioned view identities, compact tiles, and bounded reviewer commands."""

from __future__ import annotations

import base64
import hashlib
import json
import struct
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from app.core.evals.decisions.schema import Contract
from app.core.evals.metrics.system_one.metric import AUTOMATIC_METRICS, METRIC_BITS, canonical
from app.core.miner.policy import LAYOUT_VERSION, Quality
from app.registry.exceptions import ConflictError, ValidationError

STATUS = tuple(q.value for q in Quality)
POINT = struct.Struct("<HHQHH")
WIDE_POINT = struct.Struct("<HHQIH")
_LEGACY_BITS = {name: METRIC_BITS[name] for name in AUTOMATIC_METRICS}
_LEGACY_MASK = sum(_LEGACY_BITS.values())
_METRIC_MASK = sum(METRIC_BITS.values())
POINT_LIMIT = 50000
RANKING_VERSION = 5
AuditLane = Literal["population", "passed", "uncertain", "diagnostics", "outcome"]
InboxLane = Literal["active", "severe", "singletons", "unclassified", "reviewing", "quiet", "all"]


class View(Contract):
    """Canonical cohort and visual filters shared by overview, list, tile and links."""

    kind: Literal["trace", "session"] = "trace"
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    environment: str | None = Field(default=None, max_length=255)
    release: str | None = Field(default=None, max_length=255)
    metric: str | None = Field(default=None, max_length=256)
    issue: UUID | None = None
    quality: Quality | None = None
    spec: str | None = Field(default=None, max_length=64)
    policy_version: int | None = Field(default=None, ge=1, le=2**31 - 1)
    provider_revision: str | None = Field(default=None, max_length=128)
    adapter: str | None = Field(default=None, max_length=96)
    workflow: str | None = Field(default=None, max_length=512)
    selection: UUID | None = None

    @property
    def narrowed(self) -> bool:
        """Only whole time ranges can use a project's full-population rollups."""
        return any(
            value is not None
            for value in (
                self.metric,
                self.issue,
                self.quality,
                self.spec,
                self.release,
                self.workflow,
                self.environment,
                self.selection,
                self.policy_version,
                self.provider_revision,
                self.adapter,
            )
        )

    @property
    def mask(self) -> int:
        """Match all selected failed metrics, allowing other failures as well."""
        names = set(self.metric.split(",")) if self.metric else set()
        if not names <= METRIC_BITS.keys():
            raise ValidationError("Unknown decision metric.")
        return sum(METRIC_BITS[n] for n in names)

    def identifier(self, project: UUID, version: int) -> str:
        """Bind cursors and viewport pages to the project, layout and complete filter state."""
        data = [str(project), version, self.model_dump(mode="json"), LAYOUT_VERSION, RANKING_VERSION]
        return hashlib.sha256(canonical(data).encode()).hexdigest()[:32]


class Review(Contract):
    """Scope-sensitive append-only issue decision."""

    action: Literal[
        "confirm",
        "assign",
        "unassign",
        "dismiss",
        "mute",
        "merge",
        "split",
        "investigating",
        "mitigated",
        "resolved",
        "reopen",
        "awaiting_verification",
    ]
    reason: str = Field(min_length=1, max_length=500)
    expected_revision: int = Field(gt=0)
    destination: UUID | None = None
    assignee_membership_id: UUID | None = None
    targets: tuple[int, ...] = Field(default=(), max_length=200)

    @model_validator(mode="after")
    def validate_action(self):
        """Require explicit destination and member sets for structural edits."""
        if (
            not self.reason.strip()
            or (self.action == "assign") != (self.assignee_membership_id is not None)
            or (self.action == "merge") != (self.destination is not None)
            or (self.action == "split") != bool(self.targets)
        ):
            raise ValueError(
                "Provide a reason and only the member, merge destination or split targets required by the action."
            )
        return self


Coordinate = Annotated[int, Field(ge=0, le=65535, strict=True)]


class Selection(Contract):
    """Short-lived lasso in quantized world coordinates."""

    polygon: tuple[tuple[Coordinate, Coordinate], ...] = Field(min_length=3, max_length=128)
    snapshot: str | None = Field(default=None, min_length=32, max_length=32)
    follow_updates: bool = Field(default=False, strict=True)
    layout: int | None = Field(default=None, strict=True, ge=1)

    @model_validator(mode="after")
    def scope(self):
        """Only explicitly requested live outlines can move to a new snapshot."""
        if self.follow_updates:
            if self.snapshot is not None or self.layout != LAYOUT_VERSION:
                raise ValueError("Use the current layout and omit the snapshot to track a live area.")
        elif not self.snapshot or self.layout not in (None, LAYOUT_VERSION):
            raise ValueError("Pin a selection to the displayed snapshot and layout.")
        return self


def cursor(snapshot: str, *keys) -> str:
    """Encode a keyset position. Filters and authorization are always reapplied server-side."""
    return base64.urlsafe_b64encode(canonical([snapshot, *keys]).encode()).decode()


def resume(token: str | None, snapshot: str, count: int) -> list | None:
    """Reject malformed, obsolete and cross-cohort cursors."""
    if token is None:
        return None
    try:
        if len(token) > 1024:
            raise ValueError
        values = json.loads(base64.urlsafe_b64decode(token))
        if not isinstance(values, list) or len(values) != count + 1 or values[0] != snapshot:
            raise ValueError
        return values[1:]
    except (ValueError, TypeError, UnicodeError):
        raise ConflictError("Expired cursor. Refresh this view.") from None


def tile_bytes(
    rows: list,
    *,
    snapshot: str,
    aggregate: bool,
    bounds: tuple,
    total: int,
    secondary: dict[str, list[int]] | None = None,
    secondary_truncated: bool = False,
) -> bytes:
    """Four-byte JSON length, dictionary and little-endian 16- or 18-byte records."""
    groups = {}
    # Preserve 16-byte records for the original six checks. Wide tiles
    # reserve 20 failure bits, five primary-family bits and a severe flag.
    wide = any(row[4] & ~_LEGACY_MASK or (row[6] and row[6] not in _LEGACY_BITS) for row in rows)
    point, shift = (WIDE_POINT, 24) if wide else (POINT, 10)
    buf = bytearray(len(rows) * point.size)
    for i, (x, y, handle, quality, mask, issue, family, severe) in enumerate(rows):
        index = groups.setdefault(str(issue), len(groups) + 1) if issue else 0
        if mask & ~_METRIC_MASK or mask >= (1 << 20):
            raise ValueError("Invalid tile metric mask.")
        primary = METRIC_BITS[family].bit_length() if family else 0
        flags = STATUS.index(quality) | (mask << 4) | (primary << shift) | (bool(severe) << (29 if wide else 13))
        point.pack_into(buf, i * point.size, int(x), int(y), int(handle), flags, index)
    header = canonical(
        dict(
            format=2 if wide else 1,
            layout=LAYOUT_VERSION,
            snapshot=snapshot,
            aggregate=aggregate,
            total=total,
            bounds=bounds,
            groups=list(groups),
            secondary=secondary or {},
            secondary_truncated=secondary_truncated,
            status=STATUS,
            metrics=METRIC_BITS if wide else _LEGACY_BITS,
            records=len(rows),
        )
    ).encode()
    return struct.pack("<I", len(header)) + header + buf


TileKey = Annotated[str, Field(pattern=r"^(?:[0-9]|1[0-2])/(?:0|[1-9][0-9]{0,3})/(?:0|[1-9][0-9]{0,3})$")]


class Viewport(Contract):
    """One bounded viewport request for projects changing faster than separate tile reads."""

    lane: InboxLane = "active"
    tiles: tuple[TileKey, ...] = Field(default=(), max_length=12)
    nodes: bool = False
    bounds: tuple[int, int, int, int] | None = None
    focus: int | None = Field(default=None, gt=0, lt=2**63)
    conversation: int | None = Field(default=None, gt=0, lt=2**63)
    issue: UUID | None = None

    @model_validator(mode="after")
    def bounded(self):
        """Reject overlapping zoom levels, duplicates and invalid world coordinates up front."""
        if len(set(self.tiles)) != len(self.tiles) or len({t.split("/")[0] for t in self.tiles}) > 1:
            raise ValueError("Use distinct tiles of one zoom level.")
        for tile in self.tiles:
            z, x, y = map(int, tile.split("/"))
            if max(x, y) >= 1 << z:
                raise ValueError("Tile outside the map.")
        if self.bounds:
            x0, y0, x1, y1 = self.bounds
            if not (0 <= x0 < x1 <= 65536 and 0 <= y0 < y1 <= 65536):
                raise ValueError("Invalid viewport bounds.")
        elif self.focus:
            raise ValueError("Provide bounds for a conversation path.")
        return self
