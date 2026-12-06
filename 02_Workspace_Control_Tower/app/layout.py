"""Pure, privacy-safe Explorer layout validation and normalization.

This module never talks to Windows.  It turns a saved local rectangle into a
safe rectangle for a current monitor work-area list.  The adapter is the only
layer allowed to read or write actual window geometry.
"""

from __future__ import annotations

from dataclasses import dataclass

from .constants import (
    DEFAULT_LAYOUT_HEIGHT,
    DEFAULT_LAYOUT_WIDTH,
    LAYOUT_STATE_NORMAL,
    MAX_LAYOUT_DIMENSION,
    MIN_LAYOUT_HEIGHT,
    MIN_LAYOUT_WIDTH,
)
from .models import WindowLayout


WorkArea = tuple[int, int, int, int]


@dataclass(frozen=True)
class LayoutNormalization:
    layout: WindowLayout
    reason_code: str
    clamped: bool = False
    monitor_fallback: bool = False


def _valid_work_area(value: object) -> bool:
    return (
        isinstance(value, tuple)
        and len(value) == 4
        and all(isinstance(part, int) and not isinstance(part, bool) for part in value)
        and value[2] > 0
        and value[3] > 0
    )


def _default_for(work_area: WorkArea, monitor_index: int) -> WindowLayout:
    left, top, width, height = work_area
    safe_width = min(DEFAULT_LAYOUT_WIDTH, width)
    safe_height = min(DEFAULT_LAYOUT_HEIGHT, height)
    return WindowLayout(
        enabled=True,
        x=left + min(20, max(0, width - safe_width)),
        y=top + min(20, max(0, height - safe_height)),
        width=safe_width,
        height=safe_height,
        state=LAYOUT_STATE_NORMAL,
        monitor_index=monitor_index,
        work_area=work_area,
    )


def normalize_for_work_areas(
    saved: WindowLayout,
    work_areas: list[WorkArea] | tuple[WorkArea, ...],
) -> LayoutNormalization:
    """Return a visible, bounded layout without exposing raw geometry.

    A saved monitor ordinal is used only as a local hint.  If the saved work
    area is no longer present, the first current work area is used and the
    fixed ``LAYOUT_MONITOR_FALLBACK`` reason is returned.
    """

    valid_areas = [area for area in work_areas if _valid_work_area(area)]
    if not valid_areas:
        # A real adapter should always provide one work area, but retaining a
        # deterministic synthetic area keeps the service safe under failure.
        valid_areas = [(0, 0, 1920, 1080)]

    try:
        saved.validate()
    except ValueError:
        return LayoutNormalization(
            layout=_default_for(valid_areas[0], 0),
            reason_code="LAYOUT_INVALID_GEOMETRY",
            clamped=True,
            monitor_fallback=True,
        )

    selected_index: int | None = None
    monitor_fallback = False
    if saved.work_area is not None:
        try:
            selected_index = valid_areas.index(saved.work_area)
        except ValueError:
            selected_index = None
            monitor_fallback = True
    if selected_index is None and saved.monitor_index is not None:
        if 0 <= saved.monitor_index < len(valid_areas) and not monitor_fallback:
            selected_index = saved.monitor_index
        elif 0 <= saved.monitor_index < len(valid_areas) and saved.work_area is None:
            selected_index = saved.monitor_index
        else:
            monitor_fallback = True
    if selected_index is None:
        selected_index = 0
        if saved.monitor_index is not None or saved.work_area is not None:
            monitor_fallback = True

    work_area = valid_areas[selected_index]
    left, top, area_width, area_height = work_area
    invalid_size = (
        saved.width <= 0
        or saved.height <= 0
        or saved.width > MAX_LAYOUT_DIMENSION
        or saved.height > MAX_LAYOUT_DIMENSION
    )
    if invalid_size:
        fallback = _default_for(work_area, selected_index)
        return LayoutNormalization(
            layout=fallback,
            reason_code="LAYOUT_INVALID_GEOMETRY",
            clamped=True,
            monitor_fallback=monitor_fallback,
        )

    width = max(MIN_LAYOUT_WIDTH, min(saved.width, area_width, MAX_LAYOUT_DIMENSION))
    height = max(MIN_LAYOUT_HEIGHT, min(saved.height, area_height, MAX_LAYOUT_DIMENSION))
    # A small monitor can be smaller than the normal lower bound.
    width = min(width, area_width)
    height = min(height, area_height)
    max_x = left + max(0, area_width - width)
    max_y = top + max(0, area_height - height)
    x = min(max(saved.x, left), max_x)
    y = min(max(saved.y, top), max_y)
    clamped = (x, y, width, height) != (saved.x, saved.y, saved.width, saved.height)
    normalized = WindowLayout(
        enabled=True,
        x=x,
        y=y,
        width=width,
        height=height,
        state=saved.state,
        monitor_index=selected_index,
        work_area=work_area,
    )
    if monitor_fallback:
        reason = "LAYOUT_MONITOR_FALLBACK"
    elif clamped:
        reason = "LAYOUT_CLAMPED"
    else:
        reason = "LAYOUT_APPLY_OK"
    return LayoutNormalization(
        layout=normalized,
        reason_code=reason,
        clamped=clamped,
        monitor_fallback=monitor_fallback,
    )


__all__ = ["LayoutNormalization", "WorkArea", "normalize_for_work_areas"]
