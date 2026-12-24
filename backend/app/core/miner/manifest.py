"""Compact current evidence references, independent of recorded prompt or response text.

A trace, span or conversation turn commonly supplies several fields. Store
its immutable locator once. Keep the original field order because handles
are one-based positions referenced by diagnostics and issue memberships.
"""

from __future__ import annotations

from typing import Any

_FORMAT = "refs-1"
_TYPED = "refs-2"
_SOURCE = ("trace_id", "at", "status", "turn", "span_id", "parent_id", "operation")
_TYPED_SOURCE = (*_SOURCE, "span_kind")
_KEYS = frozenset((*_TYPED_SOURCE, "handle", "field", "hash", "availability"))


def pack_manifest(references: list[dict]) -> list:
    """Share source locators across references. Reject lossy or reordered input."""
    typed = any("span_kind" in ref for ref in references)
    keys = _TYPED_SOURCE if typed else _SOURCE
    locators: dict[tuple, int] = {}
    fields = []
    for i, ref in enumerate(references, 1):
        if ref["handle"] != f"E{i}" or not _KEYS.issuperset(ref) or None in ref.values():
            raise ValueError("Unexpected evidence reference layout.")
        source = tuple(ref.get(key) for key in keys)
        index = locators.setdefault(source, len(locators))
        fields.append([index, ref["field"], ref["availability"], ref["hash"]])
    return [_TYPED if typed else _FORMAT, list(locators), fields]


def unpack_manifest(data: list) -> list[dict[str, Any]]:
    """Read both original reference objects and explicitly versioned compact bindings."""
    if not data or isinstance(data[0], dict):
        if not all(isinstance(ref, dict) for ref in data):
            raise ValueError("Mixed evidence reference formats.")
        return data
    if data[0] not in (_FORMAT, _TYPED) or len(data) != 3:
        raise ValueError("Unknown evidence reference format.")
    keys = _TYPED_SOURCE if data[0] == _TYPED else _SOURCE
    sources = [{k: v for k, v in zip(keys, row, strict=True) if v is not None} for row in data[1]]
    result = []
    for i, (index, field, availability, digest) in enumerate(data[2], 1):
        if type(index) is not int or not 0 <= index < len(sources):
            raise ValueError("Invalid evidence locator.")
        result.append(
            {**sources[index], "handle": f"E{i}", "field": field, "availability": availability, "hash": digest}
        )
    return result
