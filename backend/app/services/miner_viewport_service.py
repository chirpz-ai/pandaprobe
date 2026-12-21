"""One-shot viewport read for projects with sustained concurrent writes."""

from __future__ import annotations

import base64

from app.core.miner.views import Viewport
from app.infrastructure.db.repositories.miner_issues_repo import IssueRepository
from app.infrastructure.db.repositories.miner_views_repo import MinerViews
from app.registry.exceptions import NotFoundError, ValidationError


async def read_viewport(reader: MinerViews, body: Viewport) -> dict:
    """Assemble optional UI resources in the same short read-only snapshot.

    Tiles retain the ordinary binary wire format. This fallback wraps them
    in base64 so the browser can fill its ordinary typed tile cache before
    advancing the visible watermark. No transaction survives the request.
    """
    if (body.bounds or body.conversation) and reader.view.kind != "trace":
        raise ValidationError("Session links require a trace view.")
    issues = IssueRepository(reader)
    result = {
        "overview": await reader.overview(),
        "issues": await issues.ranked(50, lane=body.lane),
        "tiles": {},
    }
    size = 0
    for key in body.tiles:
        z, x, y = map(int, key.split("/"))
        payload = await reader.tile(z, x, y)
        size += len(payload)
        if size > 12 * 1024 * 1024:
            raise ValidationError("Viewport too large. Request fewer tiles.")
        result["tiles"][key] = base64.b64encode(payload).decode()
    if body.nodes:
        result["nodes"] = await reader.nodes(100)
    if body.bounds:
        result["links"] = await reader.links(limit=5000, bounds=body.bounds, focus=None, after=None)
    # A drawer's immediate neighbors can be outside the viewport. The
    # focused target may have moved or disappeared since the last snapshot.
    for key, target, bounds in (
        ("path", body.focus, body.bounds),
        ("conversation", body.conversation, (0, 0, 65536, 65536)),
    ):
        if target and bounds:
            try:
                result[key] = await reader.links(limit=5000, bounds=bounds, focus=target, after=None)
            except NotFoundError:
                result[key] = None
    if body.issue:
        try:
            result["detail"] = await issues.detail(body.issue)
            result["members"] = await reader.nodes(100, issue=body.issue)
        except NotFoundError:
            # The last member may have disappeared since the previous view.
            result["detail"] = None
    return result
