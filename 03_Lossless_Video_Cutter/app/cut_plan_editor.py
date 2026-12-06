"""In-memory cut-plan editor with bounded Undo/Redo, built on frozen B003 APIs.

The editor stores only immutable segment values in its history. It does not retain
source/output paths, probe media, invoke FFmpeg, or execute a batch.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Iterable, Sequence

from cut_plan_store import (
    CutPlan,
    CutPlanError,
    MAX_SEGMENTS,
    PlanSegment,
    load_plan,
    new_plan,
    preview_plan,
    save_plan,
    validate_plan,
)


class PlanEditError(ValueError):
    """Stable editor error code for display by a GUI or CLI."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class CutPlanEditor:
    """Transactional edit model for a B003 plan.

    A new editor without an initial plan is an unsaved, empty draft. Empty drafts
    are intentionally not convertible to B003 CutPlan and cannot be saved or
    previewed until at least one valid segment exists.
    """

    UNDO_LIMIT = 20

    def __init__(self, initial_plan: CutPlan | None = None):
        if initial_plan is None:
            self._segments: tuple[PlanSegment, ...] = ()
            self._saved_segments: tuple[PlanSegment, ...] | None = None
        else:
            try:
                normalized = validate_plan(initial_plan)
            except CutPlanError as exc:
                raise PlanEditError(exc.code) from exc
            self._segments = normalized.segments
            self._saved_segments = normalized.segments
        self._undo: list[tuple[PlanSegment, ...]] = []
        self._redo: list[tuple[PlanSegment, ...]] = []

    @classmethod
    def from_file(cls, path: Path | str) -> "CutPlanEditor":
        """Load through B003 validation and start with a clean edit history."""
        try:
            return cls(load_plan(path))
        except CutPlanError as exc:
            raise PlanEditError(exc.code) from exc

    @property
    def segments(self) -> tuple[PlanSegment, ...]:
        return self._segments

    @property
    def segment_count(self) -> int:
        return len(self._segments)

    @property
    def is_dirty(self) -> bool:
        return self._saved_segments is None or self._segments != self._saved_segments

    @property
    def is_saved(self) -> bool:
        return self._saved_segments is not None and self._segments == self._saved_segments

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    @property
    def undo_depth(self) -> int:
        return len(self._undo)

    @property
    def redo_depth(self) -> int:
        return len(self._redo)

    def status(self) -> dict[str, object]:
        """Return UI-safe state without paths or media metadata."""
        return {
            "segment_count": self.segment_count,
            "is_dirty": self.is_dirty,
            "is_saved": self.is_saved,
            "can_undo": self.can_undo,
            "can_redo": self.can_redo,
            "undo_depth": self.undo_depth,
            "redo_depth": self.redo_depth,
            "undo_limit": self.UNDO_LIMIT,
            "empty_draft": self.segment_count == 0,
        }

    def _normalized_candidate(
        self, values: Iterable[PlanSegment]
    ) -> tuple[PlanSegment, ...]:
        rows = list(values)
        if len(rows) > MAX_SEGMENTS:
            raise PlanEditError("SEGMENT_COUNT_INVALID")
        if not rows:
            return ()
        renumbered = tuple(replace(item, order=index) for index, item in enumerate(rows, 1))
        try:
            return new_plan(renumbered).segments
        except CutPlanError as exc:
            raise PlanEditError(exc.code) from exc

    def _commit(self, candidate: Iterable[PlanSegment]) -> bool:
        normalized = self._normalized_candidate(candidate)
        if normalized == self._segments:
            return False
        self._undo.append(self._segments)
        if len(self._undo) > self.UNDO_LIMIT:
            del self._undo[0 : len(self._undo) - self.UNDO_LIMIT]
        self._segments = normalized
        self._redo.clear()
        return True

    def _index_for(self, segment_id: str) -> int:
        for index, item in enumerate(self._segments):
            if item.segment_id == segment_id:
                return index
        raise PlanEditError("SEGMENT_ID_NOT_FOUND")

    def add_segment(
        self,
        segment_id: str,
        start_ms: int,
        end_ms: int,
        *,
        display_name: str | None = None,
        order: int | None = None,
    ) -> bool:
        """Insert a segment at a 1-based order, defaulting to the end."""
        if order is None:
            order = len(self._segments) + 1
        if isinstance(order, bool) or not isinstance(order, int):
            raise PlanEditError("SEGMENT_ORDER_INVALID")
        if not 1 <= order <= len(self._segments) + 1:
            raise PlanEditError("SEGMENT_ORDER_INVALID")
        candidate = list(self._segments)
        candidate.insert(order - 1, PlanSegment(segment_id, start_ms, end_ms, order, display_name))
        return self._commit(candidate)

    def update_times(
        self,
        segment_id: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> bool:
        """Change either or both millisecond boundaries as one undoable action."""
        if start_ms is None and end_ms is None:
            raise PlanEditError("NO_TIME_CHANGE")
        index = self._index_for(segment_id)
        current = self._segments[index]
        candidate = list(self._segments)
        candidate[index] = replace(
            current,
            start_ms=current.start_ms if start_ms is None else start_ms,
            end_ms=current.end_ms if end_ms is None else end_ms,
        )
        return self._commit(candidate)

    def delete_segment(self, segment_id: str) -> bool:
        """Remove one segment; an empty draft is allowed in memory only."""
        index = self._index_for(segment_id)
        candidate = list(self._segments)
        del candidate[index]
        return self._commit(candidate)

    def move_segment(self, segment_id: str, new_order: int) -> bool:
        """Move a row to a 1-based order and renumber all rows contiguously."""
        if isinstance(new_order, bool) or not isinstance(new_order, int):
            raise PlanEditError("SEGMENT_ORDER_INVALID")
        if not 1 <= new_order <= len(self._segments):
            raise PlanEditError("SEGMENT_ORDER_INVALID")
        old_index = self._index_for(segment_id)
        if old_index == new_order - 1:
            return False
        candidate = list(self._segments)
        item = candidate.pop(old_index)
        candidate.insert(new_order - 1, item)
        return self._commit(candidate)

    def rename_segment(self, segment_id: str, display_name: str | None) -> bool:
        """Set a B003-safe display label or clear it with None."""
        index = self._index_for(segment_id)
        candidate = list(self._segments)
        candidate[index] = replace(candidate[index], display_name=display_name)
        return self._commit(candidate)

    def undo(self) -> dict[str, object]:
        if not self._undo:
            raise PlanEditError("UNDO_EMPTY")
        self._redo.append(self._segments)
        self._segments = self._undo.pop()
        return self.status()

    def redo(self) -> dict[str, object]:
        if not self._redo:
            raise PlanEditError("REDO_EMPTY")
        self._undo.append(self._segments)
        if len(self._undo) > self.UNDO_LIMIT:
            del self._undo[0 : len(self._undo) - self.UNDO_LIMIT]
        self._segments = self._redo.pop()
        return self.status()

    def as_plan(self) -> CutPlan:
        if not self._segments:
            raise PlanEditError("EMPTY_DRAFT_NOT_A_B003_PLAN")
        try:
            return new_plan(self._segments)
        except CutPlanError as exc:
            raise PlanEditError(exc.code) from exc

    def save_to(self, path: Path | str) -> Path:
        """Create a new B003 plan; retain dirty state if the save fails."""
        plan = self.as_plan()
        try:
            destination = save_plan(plan, path)
        except CutPlanError as exc:
            raise PlanEditError(exc.code) from exc
        self._saved_segments = self._segments
        return destination

    def preview(
        self,
        *,
        source_duration_ms: int | None = None,
        existing_output_names: Sequence[str] | None = None,
        output_suffix: str = ".mp4",
    ) -> dict[str, object]:
        """Use B003's local-only preview and expose items that still need review."""
        plan = self.as_plan()
        try:
            result = preview_plan(
                plan,
                source_duration_ms=source_duration_ms,
                existing_output_names=existing_output_names,
                output_suffix=output_suffix,
            )
        except CutPlanError as exc:
            raise PlanEditError(exc.code) from exc
        unconfirmed: list[str] = []
        if source_duration_ms is None:
            unconfirmed.append("SOURCE_DURATION_UNKNOWN")
        if existing_output_names is None:
            unconfirmed.append("OUTPUT_COLLISIONS_NOT_CHECKED")
        for warning in result["warnings"]:
            code = str(warning["code"])
            if code not in unconfirmed:
                unconfirmed.append(code)
        result = dict(result)
        result["unconfirmed_items"] = unconfirmed
        result["review_required"] = bool(unconfirmed)
        result["ffmpeg_invoked"] = False
        result["media_probe_invoked"] = False
        return result


__all__ = ["CutPlanEditor", "PlanEditError"]
