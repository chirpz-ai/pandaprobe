"""Shared response schemas used across multiple route modules."""

from typing import Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class ActivityHeatmapCell(BaseModel):
    """One occupied hour of the UTC week, starting at Monday 00:00."""

    hour_of_week: int = Field(ge=0, le=167)
    count: int = Field(gt=0)


class PaginatedResponse(BaseModel, Generic[T]):
    """Wrapper for paginated list endpoints.

    Provides the total count alongside the page of items so that
    clients (dashboards, SDKs) can render pagination controls.
    """

    items: list[T]
    total: int
    limit: int
    offset: int
