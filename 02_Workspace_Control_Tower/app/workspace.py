"""Workspace CRUD, safe Explorer ownership, and operation counters."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
import os
import threading
import time
from typing import Iterable

from .config_store import ConfigError, ConfigStore
from .constants import (
    DEFAULT_ITEM_RISK,
    MAX_ITEMS,
    MAX_SLOTS,
    PROJECT_ROOT,
    RISK_NORMAL,
    ROLE_CHOICES,
    is_item_type,
    is_role,
    is_risk_class,
)
from .diagnostics import (
    DiagnosticMetrics,
    TroubleRecorder,
    build_report,
    exception_category,
    privacy_self_check,
    save_report_files,
)
from .layout import normalize_for_work_areas
from .explorer_adapter import (
    CloseResult,
    ExplorerAdapter,
    ExplorerWindow,
    FakeExplorerAdapter,
    GeometryResult,
    OpenResult,
    SnapshotObservation,
    WindowsExplorerAdapter,
    WindowGeometry,
    normalize_location,
)
from .models import (
    FolderSlot,
    Project,
    WorkspaceConfig,
    WorkspaceItem,
    WindowLayout,
    new_item_id,
    new_project_id,
    now_local_iso,
    validate_display_color,
)


_LAYOUT_UNSET = object()
_COLOR_UNSET = object()
OPEN_OWNERSHIP_WAIT_SECONDS = 2.4
OPEN_OWNERSHIP_POLL_INTERVAL_SECONDS = 0.15


@dataclass
class ManagedExplorer:
    """Session-only ownership proof for one Explorer window."""

    window_id: str
    expected_path: str
    project_id: str
    slot_number: int
    item_id: str = ""


@dataclass
class OperationResult:
    action: str
    project_id: str | None = None
    success_count: int = 0
    failure_count: int = 0
    safe_skip_count: int = 0
    duplicate_count: int = 0
    layout_saved_count: int = 0
    layout_apply_attempt_count: int = 0
    layout_apply_ok_count: int = 0
    layout_safe_skip_count: int = 0
    layout_clamp_count: int = 0
    enumerated_hwnd_count: int = 0
    shell_entry_count: int = 0
    locatable_hwnd_count: int = 0
    new_hwnd_count: int = 0
    new_hwnd_with_location_count: int = 0
    matching_target_count: int = 0
    ownership_confirmed_count: int = 0
    shell_query_elapsed_ms: int = 0
    shell_query_status: str = "SHELL_LOCATION_QUERY_INTERNAL_ERROR"
    ownership_status: str = "OPEN_OWNERSHIP_UNCONFIRMED"
    reason_codes: list[str] = field(default_factory=list)
    status: str = "success"

    @property
    def completed_without_failure(self) -> bool:
        return (
            self.status == "success"
            and self.failure_count == 0
            and self.safe_skip_count == 0
            and self.layout_safe_skip_count == 0
        )

    def add_reason(self, reason_code: str) -> None:
        if reason_code not in self.reason_codes:
            self.reason_codes.append(reason_code)

    def merge(self, other: "OperationResult") -> None:
        self.success_count += other.success_count
        self.failure_count += other.failure_count
        self.safe_skip_count += other.safe_skip_count
        self.duplicate_count += other.duplicate_count
        self.layout_saved_count += other.layout_saved_count
        self.layout_apply_attempt_count += other.layout_apply_attempt_count
        self.layout_apply_ok_count += other.layout_apply_ok_count
        self.layout_safe_skip_count += other.layout_safe_skip_count
        self.layout_clamp_count += other.layout_clamp_count
        self.enumerated_hwnd_count += other.enumerated_hwnd_count
        self.shell_entry_count += other.shell_entry_count
        self.locatable_hwnd_count += other.locatable_hwnd_count
        self.new_hwnd_count += other.new_hwnd_count
        self.new_hwnd_with_location_count += other.new_hwnd_with_location_count
        self.matching_target_count += other.matching_target_count
        self.ownership_confirmed_count += other.ownership_confirmed_count
        self.shell_query_elapsed_ms += other.shell_query_elapsed_ms
        if other.shell_query_status != "SHELL_LOCATION_QUERY_INTERNAL_ERROR":
            self.shell_query_status = other.shell_query_status
        if other.ownership_status != "OPEN_OWNERSHIP_UNCONFIRMED":
            self.ownership_status = other.ownership_status
        for reason in other.reason_codes:
            self.add_reason(reason)
        if other.status in {"failure", "partial", "safe_skip"}:
            self.status = "partial" if self.success_count or self.safe_skip_count else "failure"
        elif other.status == "noop" and self.status == "success":
            self.status = "noop"


class WorkspaceService:
    """Application service shared by the Tk UI and synthetic tests."""

    def __init__(
        self,
        store: ConfigStore | None = None,
        adapter: ExplorerAdapter | None = None,
    ) -> None:
        self.store = store or ConfigStore()
        self.config: WorkspaceConfig = self.store.load()
        self.adapter = adapter or WindowsExplorerAdapter()
        self.metrics = DiagnosticMetrics()
        self.shell_adapter_available, self.shell_reason_code = self.adapter.availability()
        self.metrics.record_reason(self.shell_reason_code)
        self.trouble_recorder = TroubleRecorder()
        self.ownership: dict[str, list[ManagedExplorer]] = {}
        self._lock = threading.RLock()
        self._last_snapshot_observation = SnapshotObservation()
        self._last_open_wait_timed_out = False
        self._ensure_active_project()

    # ----- configuration and Project CRUD ---------------------------------

    @property
    def projects(self) -> list[Project]:
        with self._lock:
            return list(self.config.projects)

    @property
    def active_project(self) -> Project | None:
        with self._lock:
            return self._active_project()

    @property
    def active_index(self) -> int | None:
        with self._lock:
            active = self._active_project()
            if active is None:
                return None
            return self.config.projects.index(active)

    @property
    def active_index_one_based(self) -> int | None:
        index = self.active_index
        return None if index is None else index + 1

    def _active_project(self) -> Project | None:
        if self.config.active_project_id is None:
            return None
        return next(
            (
                project
                for project in self.config.projects
                if project.project_id == self.config.active_project_id
            ),
            None,
        )

    def _ensure_active_project(self) -> None:
        if self.config.active_project_id is None and self.config.projects:
            self.config.active_project_id = self.config.projects[0].project_id
        elif self.config.active_project_id is not None and self._active_project() is None:
            self.config.active_project_id = (
                self.config.projects[0].project_id if self.config.projects else None
            )

    def _find_project(self, project_id: str) -> Project:
        for project in self.config.projects:
            if project.project_id == project_id:
                return project
        raise KeyError("project not found")

    def _persist(self) -> None:
        self.config.normalize_order()
        self.store.save(self.config)

    def add_project(
        self,
        display_name: str,
        created_at_local: str | None = None,
    ) -> Project:
        name = str(display_name).strip() if display_name else ""
        with self._lock:
            previous = deepcopy(self.config)
            project = Project(
                project_id=new_project_id(),
                display_name=name,
                order=len(self.config.projects),
                created_at_local=created_at_local or now_local_iso(),
            )
            self.config.projects.append(project)
            self._ensure_active_project()
            try:
                self._persist()
            except ConfigError:
                self.config = previous
                raise
            return project

    def rename_project(self, project_id: str, display_name: str) -> None:
        name = str(display_name).strip() if display_name else ""
        with self._lock:
            previous = deepcopy(self.config)
            self._find_project(project_id).display_name = name
            try:
                self._persist()
            except ConfigError:
                self.config = previous
                raise

    def set_project_color(self, project_id: str, color: str | None) -> None:
        """Set or clear display_color for a single project without altering metadata."""
        self.set_projects_color([project_id], color)

    def set_projects_color(
        self,
        project_ids: Iterable[str],
        color: str | None,
    ) -> None:
        """Set or clear display_color for multiple projects in one atomic persist."""
        target_ids = set(project_ids)
        if not target_ids:
            return
        with self._lock:
            previous = deepcopy(self.config)
            validated = validate_display_color(color)
            for project in self.config.projects:
                if project.project_id in target_ids:
                    project.display_color = validated
            try:
                self._persist()
            except ConfigError:
                self.config = previous
                raise

    def delete_project(self, project_id: str) -> None:
        """Delete only the local registration; never touch a registered folder."""

        with self._lock:
            previous = deepcopy(self.config)
            self._find_project(project_id)
            self.config.projects = [
                project for project in self.config.projects if project.project_id != project_id
            ]
            self.ownership.pop(project_id, None)
            if self.config.active_project_id == project_id:
                self.config.active_project_id = None
            self._ensure_active_project()
            try:
                self._persist()
            except ConfigError:
                self.config = previous
                raise

    def add_slot(
        self,
        project_id: str,
        role: str = "OTHER",
        path: str = "",
        enabled: bool = False,
        display_name: str = "",
        layout: WindowLayout | None = None,
    ) -> FolderSlot:
        if not is_role(role):
            raise ValueError("unknown folder role")
        with self._lock:
            previous = deepcopy(self.config)
            project = self._find_project(project_id)
            project._ensure_item_model()
            used = {slot.slot_number for slot in project.slots}
            number = next((candidate for candidate in range(1, MAX_SLOTS + 1) if candidate not in used), None)
            if number is None:
                raise ValueError("maximum folder slots reached")
            slot = FolderSlot(
                number,
                role=role,
                path=str(path),
                enabled=bool(enabled),
                display_name=str(display_name),
                item_id=new_item_id(),
                layout=layout,
            )
            project.slots.append(slot)
            project.sync_items_from_slots()
            try:
                self._persist()
            except ConfigError:
                self.config = previous
                raise
            return slot

    def add_item(
        self,
        project_id: str,
        item_type: str,
        *,
        target: str = "",
        display_name: str = "",
        enabled: bool = True,
        risk_class: str | None = None,
        role: str = "OTHER",
        metadata: dict[str, object] | None = None,
        layout: WindowLayout | None = None,
    ) -> WorkspaceItem:
        """Register an extensible member without executing it.

        FOLDER uses the V0.1-compatible slot path so existing OPEN/CLOSE
        ownership logic remains unchanged. Other types are data-only in this
        stage and are intentionally not launched by ``open_workspace``.
        """

        if not is_item_type(item_type):
            raise ValueError("unknown item type")
        if not is_role(role):
            raise ValueError("unknown item role")
        selected_risk = risk_class or DEFAULT_ITEM_RISK[item_type]
        if not is_risk_class(selected_risk):
            raise ValueError("unknown risk class")
        if item_type == "FOLDER":
            slot = self.add_slot(
                project_id,
                role=role,
                path=target,
                enabled=enabled,
                display_name=display_name,
                layout=layout,
            )
            return self._find_project(project_id).find_item(slot.item_id)

        with self._lock:
            previous = deepcopy(self.config)
            project = self._find_project(project_id)
            project._ensure_item_model()
            if len(project.items) >= MAX_ITEMS:
                raise ValueError("maximum workspace items reached")
            item = WorkspaceItem(
                item_id=new_item_id(),
                item_type=item_type,
                display_name=str(display_name),
                target=str(target),
                enabled=bool(enabled),
                order=len(project.items),
                risk_class=selected_risk,
                role=role,
                metadata=dict(metadata or {}),
                layout=layout,
            )
            project.items.append(item)
            project.sync_items_from_slots()
            try:
                self._persist()
            except ConfigError:
                self.config = previous
                raise
            return project.find_item(item.item_id)

    def add_folder_item(
        self,
        project_id: str,
        path: str,
        *,
        display_name: str = "",
        role: str = "OTHER",
        enabled: bool = True,
        layout: WindowLayout | None = None,
    ) -> WorkspaceItem:
        """Register one folder directly from a picker or future drop backend."""

        return self.add_item(
            project_id,
            "FOLDER",
            target=path,
            display_name=display_name,
            enabled=enabled,
            role=role,
            layout=layout,
        )

    def add_file_item(
        self,
        project_id: str,
        path: str,
        *,
        display_name: str = "",
        role: str = "OTHER",
        enabled: bool = True,
    ) -> WorkspaceItem:
        return self.add_item(
            project_id,
            "FILE",
            target=path,
            display_name=display_name,
            enabled=enabled,
            role=role,
        )

    def add_app_item(
        self,
        project_id: str,
        path: str,
        *,
        display_name: str = "",
        role: str = "OTHER",
        enabled: bool = True,
    ) -> WorkspaceItem:
        return self.add_item(
            project_id,
            "APPLICATION",
            target=path,
            display_name=display_name,
            enabled=enabled,
            role=role,
        )

    def add_url_item(
        self,
        project_id: str,
        url: str,
        *,
        display_name: str = "",
        role: str = "OTHER",
        enabled: bool = True,
        metadata: dict[str, object] | None = None,
    ) -> WorkspaceItem:
        return self.add_item(
            project_id,
            "URL",
            target=url,
            display_name=display_name,
            enabled=enabled,
            role=role,
            metadata=metadata,
        )

    def add_shortcut_item(
        self,
        project_id: str,
        path: str,
        *,
        display_name: str = "",
        role: str = "OTHER",
        enabled: bool = True,
    ) -> WorkspaceItem:
        return self.add_item(
            project_id,
            "SHORTCUT",
            target=path,
            display_name=display_name,
            enabled=enabled,
            role=role,
        )

    def add_zip_item(
        self,
        project_id: str,
        path: str,
        *,
        display_name: str = "",
        role: str = "OTHER",
        enabled: bool = True,
    ) -> WorkspaceItem:
        return self.add_item(
            project_id,
            "ZIP_PACKAGE",
            target=path,
            display_name=display_name,
            enabled=enabled,
            role=role,
            risk_class=DEFAULT_ITEM_RISK.get("ZIP_PACKAGE", "CAUTION"),
        )

    def find_item(self, project_id: str, item_id: str) -> WorkspaceItem:
        with self._lock:
            return self._find_project(project_id).find_item(item_id)

    def update_item(
        self,
        project_id: str,
        item_id: str,
        *,
        display_name: str | None = None,
        target: str | None = None,
        enabled: bool | None = None,
        role: str | None = None,
        risk_class: str | None = None,
        layout: WindowLayout | None | object = _LAYOUT_UNSET,
        display_color: str | None | object = _COLOR_UNSET,
    ) -> None:
        if role is not None and not is_role(role):
            raise ValueError("unknown item role")
        if risk_class is not None and not is_risk_class(risk_class):
            raise ValueError("unknown risk class")
        with self._lock:
            previous = deepcopy(self.config)
            project = self._find_project(project_id)
            project._ensure_item_model()
            item = project.find_item(item_id)
            if display_name is not None:
                item.display_name = str(display_name)
            if target is not None:
                item.target = str(target)
            if enabled is not None:
                item.enabled = bool(enabled)
            if role is not None:
                item.role = role
            if risk_class is not None:
                item.risk_class = risk_class
            if layout is not _LAYOUT_UNSET:
                if layout is not None and not isinstance(layout, WindowLayout):
                    raise ValueError("layout must be WindowLayout or None")
                item.layout = layout  # type: ignore[assignment]
            if display_color is not _COLOR_UNSET:
                if display_color is not None and not isinstance(display_color, str):
                    raise ValueError("display_color must be a string or None")
                item.display_color = validate_display_color(display_color)
            if item.item_type == "FOLDER":
                slot = next(slot for slot in project.slots if slot.item_id == item.item_id)
                slot.display_name = item.display_name
                slot.path = item.target
                slot.enabled = item.enabled
                slot.role = item.role
                if layout is not _LAYOUT_UNSET:
                    slot.layout = item.layout
                if display_color is not _COLOR_UNSET:
                    slot.display_color = item.display_color
            project.sync_items_from_slots()
            try:
                self._persist()
            except ConfigError:
                self.config = previous
                raise

    def set_item_color(
        self,
        project_id: str,
        item_id: str,
        display_color: str | None,
    ) -> None:
        """Update display color for a single item without altering other fields."""
        self.update_item(project_id, item_id, display_color=display_color)

    def set_items_color(
        self,
        project_id: str,
        item_ids: Iterable[str],
        display_color: str | None,
    ) -> None:
        """Batch-update display color for multiple items without altering other fields."""
        with self._lock:
            previous = deepcopy(self.config)
            project = self._find_project(project_id)
            project._ensure_item_model()
            target_ids = set(item_ids)
            color_norm = validate_display_color(display_color)
            for item in project.items:
                if item.item_id in target_ids:
                    item.display_color = color_norm
                    if item.item_type == "FOLDER":
                        slot = next((s for s in project.slots if s.item_id == item.item_id), None)
                        if slot is not None:
                            slot.display_color = color_norm
            project.sync_items_from_slots()
            try:
                self._persist()
            except ConfigError:
                self.config = previous
                raise

    def set_item_layout(
        self,
        project_id: str,
        item_id: str,
        layout: WindowLayout | None,
    ) -> None:
        """Persist one optional layout without changing the member target."""

        self.update_item(project_id, item_id, layout=layout)

    def reset_layout(self, project_id: str, item_id: str | None = None) -> OperationResult:
        """Remove layout metadata only; never remove a member or its path."""

        with self._lock:
            previous = deepcopy(self.config)
            project = self._find_project(project_id)
            project._ensure_item_model()
            candidates = project.sorted_items()
            if item_id is not None:
                candidates = [project.find_item(item_id)]
            result = OperationResult("layout_reset", project_id)
            for item in candidates:
                if item.item_type != "FOLDER" or item.layout is None:
                    continue
                item.layout = None
                result.success_count += 1
                slot = next((slot for slot in project.slots if slot.item_id == item.item_id), None)
                if slot is not None:
                    slot.layout = None
            if result.success_count:
                try:
                    self._persist()
                except ConfigError:
                    self.config = previous
                    raise
                self.metrics.record_reason("LAYOUT_RESET_OK")
            return result

    def clear_layout(self, project_id: str, item_id: str | None = None) -> OperationResult:
        """Alias for callers that describe the action as clearing a layout."""

        return self.reset_layout(project_id, item_id)

    def remove_item(self, project_id: str, item_id: str) -> None:
        with self._lock:
            previous = deepcopy(self.config)
            project = self._find_project(project_id)
            project._ensure_item_model()
            item = project.find_item(item_id)
            if item.item_type == "FOLDER":
                project.slots = [slot for slot in project.slots if slot.item_id != item_id]
            project.items = [candidate for candidate in project.items if candidate.item_id != item_id]
            project.sync_items_from_slots()
            try:
                self._persist()
            except ConfigError:
                self.config = previous
                raise

    def move_item(self, project_id: str, item_id: str, direction: int) -> None:
        """Move a member while preserving the folder-slot compatibility view."""

        if direction not in (-1, 1):
            raise ValueError("direction must be -1 or 1")
        with self._lock:
            previous = deepcopy(self.config)
            project = self._find_project(project_id)
            project._ensure_item_model()
            ordered = project.sorted_items()
            current_index = next(
                (index for index, item in enumerate(ordered) if item.item_id == item_id),
                None,
            )
            if current_index is None:
                raise KeyError("workspace item not found")
            neighbor_index = current_index + direction
            if not 0 <= neighbor_index < len(ordered):
                return
            current = ordered[current_index]
            neighbor = ordered[neighbor_index]
            if current.item_type == "FOLDER" and neighbor.item_type == "FOLDER":
                current_slot = next(slot for slot in project.slots if slot.item_id == current.item_id)
                neighbor_slot = next(slot for slot in project.slots if slot.item_id == neighbor.item_id)
                current_slot.slot_number, neighbor_slot.slot_number = (
                    neighbor_slot.slot_number,
                    current_slot.slot_number,
                )
            else:
                current.order, neighbor.order = neighbor.order, current.order
            project.sync_items_from_slots()
            try:
                self._persist()
            except ConfigError:
                self.config = previous
                raise

    def update_slot(
        self,
        project_id: str,
        slot_number: int,
        *,
        role: str | None = None,
        path: str | None = None,
        enabled: bool | None = None,
        display_name: str | None = None,
    ) -> None:
        if role is not None and not is_role(role):
            raise ValueError("unknown folder role")
        with self._lock:
            previous = deepcopy(self.config)
            slot = self._find_slot(project_id, slot_number)
            if role is not None:
                slot.role = role
            if path is not None:
                slot.path = str(path)
            if enabled is not None:
                slot.enabled = bool(enabled)
            if display_name is not None:
                slot.display_name = str(display_name)
            project = self._find_project(project_id)
            project.sync_items_from_slots()
            try:
                self._persist()
            except ConfigError:
                self.config = previous
                raise

    def remove_slot(self, project_id: str, slot_number: int) -> None:
        with self._lock:
            previous = deepcopy(self.config)
            project = self._find_project(project_id)
            project._ensure_item_model()
            if not any(slot.slot_number == int(slot_number) for slot in project.slots):
                raise KeyError("slot not found")
            project.slots = [slot for slot in project.slots if slot.slot_number != slot_number]
            project.sync_items_from_slots()
            try:
                self._persist()
            except ConfigError:
                self.config = previous
                raise

    def move_slot(self, project_id: str, slot_number: int, direction: int) -> None:
        """Reorder folder registrations without changing their paths or ownership."""

        if direction not in (-1, 1):
            raise ValueError("direction must be -1 or 1")
        with self._lock:
            previous = deepcopy(self.config)
            project = self._find_project(project_id)
            ordered = project.sorted_slots()
            current_index = next(
                (index for index, slot in enumerate(ordered) if slot.slot_number == int(slot_number)),
                None,
            )
            if current_index is None:
                raise KeyError("slot not found")
            neighbor_index = current_index + direction
            if not 0 <= neighbor_index < len(ordered):
                return
            ordered[current_index].slot_number, ordered[neighbor_index].slot_number = (
                ordered[neighbor_index].slot_number,
                ordered[current_index].slot_number,
            )
            project.sync_items_from_slots()
            try:
                self._persist()
            except ConfigError:
                self.config = previous
                raise

    def _find_slot(self, project_id: str, slot_number: int) -> FolderSlot:
        project = self._find_project(project_id)
        project._ensure_item_model()
        for slot in project.slots:
            if slot.slot_number == int(slot_number):
                return slot
        raise KeyError("slot not found")

    def select_active_index(self, index: int) -> None:
        with self._lock:
            project = self.config.projects[int(index)]
            self.config.active_project_id = project.project_id
            self._persist()

    # ----- Trouble Recorder ----------------------------------------------

    def _record_trouble(
        self,
        code: str,
        fields: dict[str, int | str | bool] | None = None,
    ) -> None:
        self.trouble_recorder.record(code, fields=fields)

    def _project_index(self, project_id: str | None) -> int | None:
        if project_id is None:
            return None
        for index, project in enumerate(self.config.projects, start=1):
            if project.project_id == project_id:
                return index
        return None

    def record_selection_change(self, index: int | None) -> None:
        if index is None:
            return
        self._record_trouble(
            "WORKSPACE_SELECTION_CHANGED",
            {"project_index": max(0, int(index) + 1)},
        )

    def record_drop_event(self, reason_code: str, count: int = 1) -> None:
        """Record only fixed drop counts; never retain a dropped path.

        The Qt frontend performs the local path filtering.  This small service
        boundary keeps its shared diagnostics and Trouble Recorder behavior
        identical to the existing W1C service, while ensuring that a path or
        display label cannot leak into a report.
        """

        allowed = {
            "DROP_FOLDER_REGISTERED",
            "DROP_DUPLICATE_SKIPPED",
            "DROP_NON_FOLDER_SKIPPED",
            "DROP_NO_WORKSET",
            "DROP_REGISTER_FAILED",
            "DROP_EVENT_REACHED",
        }
        safe_reason = reason_code if reason_code in allowed else "INTERNAL_ERROR"
        safe_count = max(0, int(count))
        self.metrics.record_reason(safe_reason)
        fields: dict[str, int | str] = {
            "reason_code": safe_reason,
            "success_count": safe_count,
        }
        if safe_reason == "DROP_DUPLICATE_SKIPPED":
            self.metrics.duplicate_suppression_count += safe_count
            fields = {"reason_code": safe_reason, "duplicate_count": safe_count}
        elif safe_reason in {"DROP_NON_FOLDER_SKIPPED", "DROP_REGISTER_FAILED", "DROP_NO_WORKSET"}:
            fields = {"reason_code": safe_reason, "failure_count": safe_count}
        self._record_trouble("DROP_EVENT", fields)

    def start_trouble_recording(self) -> None:
        self.trouble_recorder.start()

    def stop_trouble_recording(self) -> None:
        self.trouble_recorder.stop()

    def trouble_status(self) -> dict[str, int | bool]:
        return {
            "running": self.trouble_recorder.running,
            "elapsed_ms": self.trouble_recorder.elapsed_ms(),
            "event_count": self.trouble_recorder.event_count,
            "dropped_count": self.trouble_recorder.dropped_count,
        }

    def trouble_preview_text(self) -> str:
        return self.trouble_recorder.preview_text()

    def trouble_prepare_copy(
        self,
        canaries: Iterable[str] = (),
    ) -> tuple[bool, str, tuple[str, ...]]:
        return self.trouble_recorder.prepare_copy(canaries)

    # ----- safe Explorer operations ---------------------------------------

    def _snapshot(self) -> tuple[list[ExplorerWindow], bool]:
        self._record_trouble("SHELL_QUERY_BEGIN")
        try:
            windows = self.adapter.snapshot()
            observation = self.adapter.snapshot_observation()
            self._last_snapshot_observation = observation
            self.metrics.record_shell_observation(
                shell_query_status=observation.shell_query_status,
                shell_query_elapsed_ms=observation.shell_query_elapsed_ms,
                enumerated_hwnd_count=observation.enumerated_hwnd_count,
                shell_entry_count=observation.shell_entry_count,
                locatable_hwnd_count=observation.locatable_hwnd_count,
            )
            self._record_trouble(
                "SHELL_QUERY_END",
                observation.as_safe_fields(),
            )
            return windows, True
        except Exception as exc:
            self.metrics.record_internal_error()
            self.metrics.record_reason("OPEN_SNAPSHOT_UNAVAILABLE")
            self._last_snapshot_observation = SnapshotObservation(
                shell_query_status="SHELL_LOCATION_QUERY_INTERNAL_ERROR"
            )
            self.metrics.record_shell_observation(
                shell_query_status="SHELL_LOCATION_QUERY_INTERNAL_ERROR",
                shell_query_elapsed_ms=0,
                enumerated_hwnd_count=0,
                shell_entry_count=0,
                locatable_hwnd_count=0,
            )
            self._record_trouble(
                "INTERNAL_EXCEPTION_CATEGORY",
                {"exception_type": exception_category(exc)},
            )
            self._record_trouble(
                "SHELL_QUERY_END",
                self._last_snapshot_observation.as_safe_fields(),
            )
            return [], False

    @staticmethod
    def _path_is_directory(path: Path) -> tuple[bool, str | None]:
        try:
            if not path.exists():
                return False, "OPEN_MISSING_PATH"
            if not path.is_dir():
                return False, "OPEN_NOT_DIRECTORY"
        except OSError:
            return False, "OPEN_MISSING_PATH"
        return True, None

    def open_workspace(self, project_id: str | None = None) -> OperationResult:
        self._record_trouble(
            "OPEN_BEGIN",
            {"project_index": self._project_index(project_id)},
        )
        try:
            return self._open_workspace_impl(project_id)
        except Exception as exc:
            self._record_trouble(
                "INTERNAL_EXCEPTION_CATEGORY",
                {"exception_type": exception_category(exc)},
            )
            raise
        finally:
            self._record_trouble("OPEN_END")

    def open_item(self, project_id: str, item_id: str) -> OperationResult:
        with self._lock:
            project = self._find_project(project_id)
            member_idx = next(
                (idx for idx, it in enumerate(project.sorted_items()) if it.item_id == item_id),
                0,
            )
        self._record_trouble(
            "OPEN_BEGIN",
            {
                "project_index": self._project_index(project_id),
                "member_index": member_idx,
            },
        )
        try:
            return self._open_item_impl(project_id, item_id)
        except Exception as exc:
            self._record_trouble(
                "INTERNAL_EXCEPTION_CATEGORY",
                {"exception_type": exception_category(exc)},
            )
            raise
        finally:
            self._record_trouble("OPEN_END")

    def _open_item_impl(self, project_id: str, item_id: str) -> OperationResult:
        with self._lock:
            project = self._find_project(project_id)
            result = OperationResult("open_item", project.project_id)
            item = project.find_item(item_id)
            if not item.enabled or not item.target:
                result.status = "failure"
                result.failure_count += 1
                result.add_reason("OPEN_MISSING_PATH")
                return result

            project.last_used_at_local = now_local_iso()
            try:
                self._persist()
            except ConfigError:
                pass

            if item.item_type == "FOLDER":
                before, before_ok = self._snapshot()
                before_ids = {window.window_id for window in before}
                existing_locations = {
                    window.normalized_location
                    for window in before
                    if window.normalized_location is not None
                }
                path = Path(item.target)
                normalized = normalize_location(path)
                self.metrics.open_request_count += 1
                if normalized is None:
                    result.failure_count += 1
                    result.add_reason("OPEN_MISSING_PATH")
                    self.metrics.open_failure_count += 1
                    self.metrics.record_reason("OPEN_MISSING_PATH")
                    result.status = "failure"
                    return result
                valid, invalid_reason = self._path_is_directory(path)
                if not valid:
                    result.failure_count += 1
                    self.metrics.open_failure_count += 1
                    result.add_reason(invalid_reason or "OPEN_MISSING_PATH")
                    self.metrics.record_reason(invalid_reason or "OPEN_MISSING_PATH")
                    result.status = "failure"
                    return result
                if normalized in existing_locations:
                    result.duplicate_count += 1
                    self.metrics.duplicate_suppression_count += 1
                    result.add_reason("OPEN_EXISTING_WINDOW")
                    self.metrics.record_reason("OPEN_EXISTING_WINDOW")
                    result.status = "success"
                    return result
                try:
                    opened_result = self.adapter.open_folder(path)
                except Exception as exc:
                    self.metrics.record_internal_error()
                    self._record_trouble(
                        "INTERNAL_EXCEPTION_CATEGORY",
                        {"exception_type": exception_category(exc)},
                    )
                    opened_result = OpenResult(False, "OPEN_LAUNCH_FAILED")
                self.metrics.record_reason(opened_result.reason_code)
                if opened_result.success:
                    result.success_count += 1
                    self.metrics.open_success_count += 1
                    slot = next((s for s in project.slots if s.item_id == item.item_id), None)
                    if slot is None:
                        slot = FolderSlot(
                            0,
                            role=item.role,
                            path=item.target,
                            enabled=item.enabled,
                            display_name=item.display_name,
                            item_id=item.item_id,
                            layout=item.layout,
                            display_color=item.display_color,
                        )
                    opened = [(slot, path, opened_result)]
                    after, after_ok = self._snapshot_after_open(before_ids, opened)
                    self._add_snapshot_observation_to_result(result, self._last_snapshot_observation)
                    if before_ok and after_ok:
                        self._record_new_ownership(
                            project.project_id,
                            before_ids,
                            after,
                            opened,
                            result,
                        )
                    else:
                        if not before_ok:
                            result.add_reason("OPEN_SNAPSHOT_UNAVAILABLE")
                            self.metrics.record_reason("OPEN_SNAPSHOT_UNAVAILABLE")
                        if self._last_open_wait_timed_out:
                            result.add_reason("OPEN_OWNERSHIP_WAIT_TIMEOUT")
                            self.metrics.record_reason("OPEN_OWNERSHIP_WAIT_TIMEOUT")
                        result.add_reason("OPEN_OWNERSHIP_UNCONFIRMED")
                        self.metrics.record_reason("OPEN_OWNERSHIP_UNCONFIRMED")
                        result.ownership_status = "OPEN_OWNERSHIP_UNCONFIRMED"

                    self._apply_saved_layouts(project, result, target_item_id=item.item_id)
                    result.status = "success"
                else:
                    result.failure_count += 1
                    self.metrics.open_failure_count += 1
                    result.add_reason(opened_result.reason_code)
                    result.status = "failure"
                return result

            elif item.item_type == "FILE":
                path = Path(item.target)
                normalized = normalize_location(path)
                self.metrics.open_request_count += 1
                if normalized is None:
                    result.failure_count += 1
                    result.add_reason("OPEN_FILE_MISSING")
                    self.metrics.open_failure_count += 1
                    self.metrics.record_reason("OPEN_FILE_MISSING")
                    result.status = "failure"
                    return result
                try:
                    open_res = self.adapter.open_file(path)
                except Exception as exc:
                    self.metrics.record_internal_error()
                    self._record_trouble(
                        "INTERNAL_EXCEPTION_CATEGORY",
                        {"exception_type": exception_category(exc)},
                    )
                    open_res = OpenResult(False, "OPEN_FILE_FAILED")
                self.metrics.record_reason(open_res.reason_code)
                if open_res.success:
                    result.success_count += 1
                    self.metrics.open_success_count += 1
                    result.add_reason(open_res.reason_code)
                    result.status = "success"
                else:
                    result.failure_count += 1
                    self.metrics.open_failure_count += 1
                    result.add_reason(open_res.reason_code)
                    result.status = "failure"
                return result

            elif item.item_type == "APPLICATION":
                path = Path(item.target)
                normalized = normalize_location(path)
                self.metrics.open_request_count += 1
                if normalized is None:
                    result.failure_count += 1
                    result.add_reason("OPEN_APP_MISSING")
                    self.metrics.open_failure_count += 1
                    self.metrics.record_reason("OPEN_APP_MISSING")
                    result.status = "failure"
                    return result
                try:
                    open_res = self.adapter.open_application(path)
                except Exception as exc:
                    self.metrics.record_internal_error()
                    self._record_trouble(
                        "INTERNAL_EXCEPTION_CATEGORY",
                        {"exception_type": exception_category(exc)},
                    )
                    open_res = OpenResult(False, "OPEN_APP_FAILED")
                self.metrics.record_reason(open_res.reason_code)
                if open_res.success:
                    result.success_count += 1
                    self.metrics.open_success_count += 1
                    result.add_reason(open_res.reason_code)
                    result.status = "success"
                else:
                    result.failure_count += 1
                    self.metrics.open_failure_count += 1
                    result.add_reason(open_res.reason_code)
                    result.status = "failure"
                return result

            elif item.item_type == "URL":
                url_str = item.target.strip()
                self.metrics.open_request_count += 1
                if not url_str:
                    result.failure_count += 1
                    result.add_reason("OPEN_URL_INVALID")
                    self.metrics.open_failure_count += 1
                    self.metrics.record_reason("OPEN_URL_INVALID")
                    result.status = "failure"
                    return result
                try:
                    open_res = self.adapter.open_url(url_str)
                except Exception as exc:
                    self.metrics.record_internal_error()
                    self._record_trouble(
                        "INTERNAL_EXCEPTION_CATEGORY",
                        {"exception_type": exception_category(exc)},
                    )
                    open_res = OpenResult(False, "OPEN_URL_FAILED")
                self.metrics.record_reason(open_res.reason_code)
                if open_res.success:
                    result.success_count += 1
                    self.metrics.open_success_count += 1
                    result.add_reason(open_res.reason_code)
                    result.status = "success"
                else:
                    result.failure_count += 1
                    self.metrics.open_failure_count += 1
                    result.add_reason(open_res.reason_code)
                    result.status = "failure"
                return result

            elif item.item_type == "SHORTCUT":
                path = Path(item.target)
                normalized = normalize_location(path)
                self.metrics.open_request_count += 1
                if normalized is None:
                    result.failure_count += 1
                    result.add_reason("OPEN_SHORTCUT_MISSING")
                    self.metrics.open_failure_count += 1
                    self.metrics.record_reason("OPEN_SHORTCUT_MISSING")
                    result.status = "failure"
                    return result
                try:
                    open_res = self.adapter.open_shortcut(path)
                except Exception as exc:
                    self.metrics.record_internal_error()
                    self._record_trouble(
                        "INTERNAL_EXCEPTION_CATEGORY",
                        {"exception_type": exception_category(exc)},
                    )
                    open_res = OpenResult(False, "OPEN_SHORTCUT_FAILED")
                self.metrics.record_reason(open_res.reason_code)
                if open_res.success:
                    result.success_count += 1
                    self.metrics.open_success_count += 1
                    result.add_reason(open_res.reason_code)
                    result.status = "success"
                else:
                    result.failure_count += 1
                    self.metrics.open_failure_count += 1
                    result.add_reason(open_res.reason_code)
                    result.status = "failure"
                return result

            else:
                # SCRIPT, AUTOMATION_RECIPE, ZIP_PACKAGE (safe skip)
                result.safe_skip_count += 1
                result.add_reason("ITEM_OPEN_NOT_IMPLEMENTED")
                self.metrics.record_reason("ITEM_OPEN_NOT_IMPLEMENTED")
                result.status = "safe_skip"
                return result

    def _open_workspace_impl(self, project_id: str | None = None) -> OperationResult:
        with self._lock:
            project = self._active_project() if project_id is None else self._find_project(project_id)
            result = OperationResult("open", None if project is None else project.project_id)
            if project is None:
                result.status = "failure"
                result.failure_count += 1
                result.add_reason("OPEN_SNAPSHOT_UNAVAILABLE")
                return result

            project.last_used_at_local = now_local_iso()
            try:
                self._persist()
            except ConfigError:
                pass

            before, before_ok = self._snapshot()
            before_ids = {window.window_id for window in before}
            existing_locations = {
                window.normalized_location
                for window in before
                if window.normalized_location is not None
            }
            seen_folder_paths: set[str] = set()
            seen_other_targets: set[str] = set()
            opened: list[tuple[FolderSlot, Path, OpenResult]] = []

            for item in project.sorted_items():
                if not item.enabled or not item.target:
                    continue
                if item.item_type == "FOLDER":
                    path = Path(item.target)
                    normalized = normalize_location(path)
                    self.metrics.open_request_count += 1
                    if normalized is None:
                        result.failure_count += 1
                        result.add_reason("OPEN_MISSING_PATH")
                        self.metrics.open_failure_count += 1
                        self.metrics.record_reason("OPEN_MISSING_PATH")
                        continue
                    if normalized in seen_folder_paths:
                        result.duplicate_count += 1
                        self.metrics.duplicate_suppression_count += 1
                        result.add_reason("OPEN_DUPLICATE_SLOT")
                        self.metrics.record_reason("OPEN_DUPLICATE_SLOT")
                        continue
                    seen_folder_paths.add(normalized)
                    valid, invalid_reason = self._path_is_directory(path)
                    if not valid:
                        result.failure_count += 1
                        self.metrics.open_failure_count += 1
                        result.add_reason(invalid_reason or "OPEN_MISSING_PATH")
                        self.metrics.record_reason(invalid_reason or "OPEN_MISSING_PATH")
                        continue
                    if normalized in existing_locations:
                        result.duplicate_count += 1
                        self.metrics.duplicate_suppression_count += 1
                        result.add_reason("OPEN_EXISTING_WINDOW")
                        self.metrics.record_reason("OPEN_EXISTING_WINDOW")
                        continue
                    try:
                        opened_result = self.adapter.open_folder(path)
                    except Exception as exc:
                        self.metrics.record_internal_error()
                        self._record_trouble(
                            "INTERNAL_EXCEPTION_CATEGORY",
                            {"exception_type": exception_category(exc)},
                        )
                        opened_result = OpenResult(False, "OPEN_LAUNCH_FAILED")
                    self.metrics.record_reason(opened_result.reason_code)
                    if opened_result.success:
                        result.success_count += 1
                        self.metrics.open_success_count += 1
                        slot = next((s for s in project.slots if s.item_id == item.item_id), None)
                        if slot is None:
                            slot = FolderSlot(
                                0,
                                role=item.role,
                                path=item.target,
                                enabled=item.enabled,
                                display_name=item.display_name,
                                item_id=item.item_id,
                                layout=item.layout,
                            )
                        opened.append((slot, path, opened_result))
                    else:
                        result.failure_count += 1
                        self.metrics.open_failure_count += 1
                        result.add_reason(opened_result.reason_code)
                elif item.item_type == "FILE":
                    path = Path(item.target)
                    normalized = normalize_location(path)
                    self.metrics.open_request_count += 1
                    if normalized is None:
                        result.failure_count += 1
                        result.add_reason("OPEN_FILE_MISSING")
                        self.metrics.open_failure_count += 1
                        self.metrics.record_reason("OPEN_FILE_MISSING")
                        continue
                    if normalized in seen_other_targets:
                        result.duplicate_count += 1
                        self.metrics.duplicate_suppression_count += 1
                        result.add_reason("OPEN_DUPLICATE_ITEM")
                        self.metrics.record_reason("OPEN_DUPLICATE_ITEM")
                        continue
                    seen_other_targets.add(normalized)
                    try:
                        open_res = self.adapter.open_file(path)
                    except Exception as exc:
                        self.metrics.record_internal_error()
                        self._record_trouble(
                            "INTERNAL_EXCEPTION_CATEGORY",
                            {"exception_type": exception_category(exc)},
                        )
                        open_res = OpenResult(False, "OPEN_FILE_FAILED")
                    self.metrics.record_reason(open_res.reason_code)
                    if open_res.success:
                        result.success_count += 1
                        self.metrics.open_success_count += 1
                        result.add_reason(open_res.reason_code)
                    else:
                        result.failure_count += 1
                        self.metrics.open_failure_count += 1
                        result.add_reason(open_res.reason_code)
                elif item.item_type == "APPLICATION":
                    path = Path(item.target)
                    normalized = normalize_location(path)
                    self.metrics.open_request_count += 1
                    if normalized is None:
                        result.failure_count += 1
                        result.add_reason("OPEN_APP_MISSING")
                        self.metrics.open_failure_count += 1
                        self.metrics.record_reason("OPEN_APP_MISSING")
                        continue
                    if normalized in seen_other_targets:
                        result.duplicate_count += 1
                        self.metrics.duplicate_suppression_count += 1
                        result.add_reason("OPEN_DUPLICATE_ITEM")
                        self.metrics.record_reason("OPEN_DUPLICATE_ITEM")
                        continue
                    seen_other_targets.add(normalized)
                    try:
                        open_res = self.adapter.open_application(path)
                    except Exception as exc:
                        self.metrics.record_internal_error()
                        self._record_trouble(
                            "INTERNAL_EXCEPTION_CATEGORY",
                            {"exception_type": exception_category(exc)},
                        )
                        open_res = OpenResult(False, "OPEN_APP_FAILED")
                    self.metrics.record_reason(open_res.reason_code)
                    if open_res.success:
                        result.success_count += 1
                        self.metrics.open_success_count += 1
                        result.add_reason(open_res.reason_code)
                    else:
                        result.failure_count += 1
                        self.metrics.open_failure_count += 1
                        result.add_reason(open_res.reason_code)
                elif item.item_type == "URL":
                    url_str = item.target.strip()
                    self.metrics.open_request_count += 1
                    if not url_str:
                        result.failure_count += 1
                        result.add_reason("OPEN_URL_INVALID")
                        self.metrics.open_failure_count += 1
                        self.metrics.record_reason("OPEN_URL_INVALID")
                        continue
                    if url_str.lower() in seen_other_targets:
                        result.duplicate_count += 1
                        self.metrics.duplicate_suppression_count += 1
                        result.add_reason("OPEN_DUPLICATE_ITEM")
                        self.metrics.record_reason("OPEN_DUPLICATE_ITEM")
                        continue
                    seen_other_targets.add(url_str.lower())
                    try:
                        open_res = self.adapter.open_url(url_str)
                    except Exception as exc:
                        self.metrics.record_internal_error()
                        self._record_trouble(
                            "INTERNAL_EXCEPTION_CATEGORY",
                            {"exception_type": exception_category(exc)},
                        )
                        open_res = OpenResult(False, "OPEN_URL_FAILED")
                    self.metrics.record_reason(open_res.reason_code)
                    if open_res.success:
                        result.success_count += 1
                        self.metrics.open_success_count += 1
                        result.add_reason(open_res.reason_code)
                    else:
                        result.failure_count += 1
                        self.metrics.open_failure_count += 1
                        result.add_reason(open_res.reason_code)
                elif item.item_type == "SHORTCUT":
                    path = Path(item.target)
                    normalized = normalize_location(path)
                    self.metrics.open_request_count += 1
                    if normalized is None:
                        result.failure_count += 1
                        result.add_reason("OPEN_SHORTCUT_MISSING")
                        self.metrics.open_failure_count += 1
                        self.metrics.record_reason("OPEN_SHORTCUT_MISSING")
                        continue
                    if normalized in seen_other_targets:
                        result.duplicate_count += 1
                        self.metrics.duplicate_suppression_count += 1
                        result.add_reason("OPEN_DUPLICATE_ITEM")
                        self.metrics.record_reason("OPEN_DUPLICATE_ITEM")
                        continue
                    seen_other_targets.add(normalized)
                    try:
                        open_res = self.adapter.open_shortcut(path)
                    except Exception as exc:
                        self.metrics.record_internal_error()
                        self._record_trouble(
                            "INTERNAL_EXCEPTION_CATEGORY",
                            {"exception_type": exception_category(exc)},
                        )
                        open_res = OpenResult(False, "OPEN_SHORTCUT_FAILED")
                    self.metrics.record_reason(open_res.reason_code)
                    if open_res.success:
                        result.success_count += 1
                        self.metrics.open_success_count += 1
                        result.add_reason(open_res.reason_code)
                    else:
                        result.failure_count += 1
                        self.metrics.open_failure_count += 1
                        result.add_reason(open_res.reason_code)
                else:
                    result.safe_skip_count += 1
                    result.add_reason("ITEM_OPEN_NOT_IMPLEMENTED")
                    self.metrics.record_reason("ITEM_OPEN_NOT_IMPLEMENTED")

            after, after_ok = self._snapshot_after_open(before_ids, opened)
            self._add_snapshot_observation_to_result(result, self._last_snapshot_observation)
            if opened and before_ok and after_ok:
                self._record_new_ownership(
                    project.project_id,
                    before_ids,
                    after,
                    opened,
                    result,
                )
            elif opened:
                if not before_ok:
                    result.add_reason("OPEN_SNAPSHOT_UNAVAILABLE")
                    self.metrics.record_reason("OPEN_SNAPSHOT_UNAVAILABLE")
                if self._last_open_wait_timed_out:
                    result.add_reason("OPEN_OWNERSHIP_WAIT_TIMEOUT")
                    self.metrics.record_reason("OPEN_OWNERSHIP_WAIT_TIMEOUT")
                result.add_reason("OPEN_OWNERSHIP_UNCONFIRMED")
                self.metrics.record_reason("OPEN_OWNERSHIP_UNCONFIRMED")
                result.ownership_status = "OPEN_OWNERSHIP_UNCONFIRMED"
                self.metrics.record_ownership_observation(
                    new_hwnd_count=0,
                    new_hwnd_with_location_count=0,
                    matching_target_count=0,
                    ownership_confirmed_count=0,
                    ownership_status="OPEN_OWNERSHIP_UNCONFIRMED",
                )
                self._record_trouble(
                    "OWNERSHIP_PROBE",
                    {
                        "ownership_status": "OPEN_OWNERSHIP_UNCONFIRMED",
                        "reason_code": "OPEN_OWNERSHIP_UNCONFIRMED",
                    },
                )

            # Layout is applied only after the existing ownership proof has
            # succeeded.  A layout failure never stops the remaining Folder
            # opens and never broadens the close ownership set.
            self._apply_saved_layouts(project, result)

            if result.failure_count:
                result.status = "partial" if result.success_count or result.duplicate_count else "failure"
            elif result.safe_skip_count:
                result.status = "partial" if result.success_count else "safe_skip"
            return result

    @staticmethod
    def _add_snapshot_observation_to_result(
        result: OperationResult,
        observation: SnapshotObservation,
    ) -> None:
        result.enumerated_hwnd_count = max(
            0, int(observation.enumerated_hwnd_count)
        )
        result.shell_entry_count = max(0, int(observation.shell_entry_count))
        result.locatable_hwnd_count = max(0, int(observation.locatable_hwnd_count))
        result.shell_query_elapsed_ms = max(0, int(observation.shell_query_elapsed_ms))
        result.shell_query_status = observation.shell_query_status

    def _snapshot_after_open(
        self,
        before_ids: set[str],
        opened: list[tuple[FolderSlot, Path, OpenResult]],
    ) -> tuple[list[ExplorerWindow], bool]:
        """Allow the real shell a bounded worker-thread window to create HWNDs."""

        self._last_open_wait_timed_out = False
        after, after_ok = self._snapshot()
        if not after_ok or not opened:
            return after, after_ok

        def all_targets_observable() -> bool:
            return all(
                any(
                    window.window_id not in before_ids
                    and window.normalized_location == normalize_location(path)
                    and (
                        not open_result.window_id
                        or window.window_id == open_result.window_id
                    )
                    for window in after
                )
                for _slot, path, open_result in opened
            )

        if all_targets_observable():
            return after, True
        # Fake adapters normally return immediately.  This bounded retry is
        # only for the asynchronous creation timing of a real Explorer HWND.
        deadline = time.monotonic() + OPEN_OWNERSHIP_WAIT_SECONDS
        while time.monotonic() < deadline:
            time.sleep(min(OPEN_OWNERSHIP_POLL_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic())))
            after, after_ok = self._snapshot()
            if not after_ok:
                return after, False
            if all_targets_observable():
                return after, True
        self._last_open_wait_timed_out = True
        return after, after_ok

    def _record_new_ownership(
        self,
        project_id: str,
        before_ids: set[str],
        after: list[ExplorerWindow],
        opened: Iterable[tuple[FolderSlot, Path, OpenResult]],
        result: OperationResult,
    ) -> None:
        opened_items = list(opened)
        owned = self.ownership.setdefault(project_id, [])
        claimed = {item.window_id for item in owned}
        new_windows = [window for window in after if window.window_id not in before_ids]
        new_with_location = [
            window for window in new_windows if window.normalized_location is not None
        ]
        result.new_hwnd_count = len(new_windows)
        result.new_hwnd_with_location_count = len(new_with_location)
        matching_target_count = 0
        confirmed_count = 0
        statuses: list[str] = []
        if self._last_open_wait_timed_out:
            result.add_reason("OPEN_OWNERSHIP_WAIT_TIMEOUT")
            self.metrics.record_reason("OPEN_OWNERSHIP_WAIT_TIMEOUT")

        for slot, path, opened_result in opened_items:
            normalized = normalize_location(path)
            matching_candidates = [
                window
                for window in new_windows
                if window.window_id not in before_ids
                and window.window_id not in claimed
                and window.normalized_location == normalized
            ]
            matching_target_count += len(matching_candidates)
            candidates = matching_candidates
            if opened_result.window_id:
                candidates = [
                    window
                    for window in candidates
                    if window.window_id == opened_result.window_id
                ]
            if not candidates:
                if not new_windows:
                    if opened_result.window_id and opened_result.window_id in before_ids:
                        reason = "OPEN_TOPLEVEL_REUSED_OR_UNCHANGED"
                    else:
                        reason = "OPEN_NEW_HWND_NOT_FOUND"
                elif not new_with_location:
                    reason = "OPEN_NEW_HWND_NO_LOCATION"
                elif not matching_candidates:
                    reason = "OPEN_TARGET_NOT_MATCHED"
                else:
                    reason = "OPEN_TARGET_NOT_MATCHED"
                statuses.append(reason)
                result.add_reason(reason)
                result.add_reason("OPEN_OWNERSHIP_UNCONFIRMED")
                self.metrics.record_reason(reason)
                self.metrics.record_reason("OPEN_OWNERSHIP_UNCONFIRMED")
                continue
            window = candidates[0]
            owned.append(
                ManagedExplorer(
                    window_id=window.window_id,
                    expected_path=os.fspath(path),
                    project_id=project_id,
                    slot_number=slot.slot_number,
                    item_id=slot.item_id,
                )
            )
            claimed.add(window.window_id)
            confirmed_count += 1
            statuses.append("OPEN_OWNERSHIP_CONFIRMED")
            result.add_reason("OPEN_OWNERSHIP_CONFIRMED")
            self.metrics.record_reason("OPEN_OWNERSHIP_CONFIRMED")

        result.matching_target_count = matching_target_count
        result.ownership_confirmed_count = confirmed_count
        if confirmed_count == len(opened_items) and confirmed_count > 0:
            ownership_status = "OPEN_OWNERSHIP_CONFIRMED"
        elif statuses:
            ownership_status = statuses[-1]
        else:
            ownership_status = "OPEN_OWNERSHIP_UNCONFIRMED"
        result.ownership_status = ownership_status
        self.metrics.record_ownership_observation(
            new_hwnd_count=len(new_windows),
            new_hwnd_with_location_count=len(new_with_location),
            matching_target_count=matching_target_count,
            ownership_confirmed_count=confirmed_count,
            ownership_status=ownership_status,
        )
        self._record_trouble(
            "OWNERSHIP_PROBE",
            {
                "new_hwnd_count": len(new_windows),
                "new_hwnd_with_location_count": len(new_with_location),
                "matching_target_count": matching_target_count,
                "ownership_confirmed_count": confirmed_count,
                "ownership_status": ownership_status,
                "reason_code": ownership_status,
            },
        )

    @staticmethod
    def _layout_item(project: Project, managed: ManagedExplorer) -> WorkspaceItem | None:
        """Resolve a managed record without trusting a display label or path."""

        try:
            if managed.item_id:
                item = project.find_item(managed.item_id)
            else:
                slot = next(
                    slot for slot in project.slots if slot.slot_number == managed.slot_number
                )
                item = project.find_item(slot.item_id)
        except (KeyError, StopIteration):
            return None
        return item if item.item_type == "FOLDER" else None

    @staticmethod
    def _layout_current_window(
        managed: ManagedExplorer,
        snapshot: list[ExplorerWindow],
    ) -> tuple[ExplorerWindow | None, str | None]:
        current = next(
            (window for window in snapshot if window.window_id == managed.window_id),
            None,
        )
        if current is None:
            return None, "LAYOUT_WINDOW_GONE"
        if current.window_class not in {"CabinetWClass", "ExploreWClass"}:
            return None, "LAYOUT_IDENTITY_UNCONFIRMED"
        if current.normalized_location is None:
            return None, "LAYOUT_IDENTITY_UNCONFIRMED"
        if current.normalized_location != normalize_location(managed.expected_path):
            return None, "LAYOUT_NAVIGATED"
        return current, None

    def _record_layout_safe_skip(self, reason_code: str) -> None:
        self._record_trouble(
            "LAYOUT_SAFE_SKIP",
            {"reason_code": reason_code},
        )

    def remember_layout(self, project_id: str) -> OperationResult:
        self._record_trouble(
            "LAYOUT_CAPTURE_BEGIN",
            {"project_index": self._project_index(project_id)},
        )
        try:
            return self._remember_layout_impl(project_id)
        except Exception as exc:
            self._record_trouble(
                "INTERNAL_EXCEPTION_CATEGORY",
                {"exception_type": exception_category(exc)},
            )
            raise
        finally:
            self._record_trouble("LAYOUT_CAPTURE_END")

    def _remember_layout_impl(self, project_id: str) -> OperationResult:
        """Capture geometry from owned, still-matching Explorer windows only."""

        with self._lock:
            project = self._find_project(project_id)
            result = OperationResult("layout_save", project_id)
            records = list(self.ownership.get(project_id, []))
            if not records:
                result.add_reason("LAYOUT_IDENTITY_UNCONFIRMED")
                self.metrics.record_reason("LAYOUT_IDENTITY_UNCONFIRMED")
                self._record_layout_safe_skip("LAYOUT_IDENTITY_UNCONFIRMED")
                return result
            snapshot, snapshot_ok = self._snapshot()
            if not snapshot_ok:
                self.metrics.record_internal_error()
                self.metrics.record_reason("LAYOUT_CAPTURE_UNAVAILABLE")
                result.layout_safe_skip_count = len(records)
                self.metrics.layout_safe_skip_count += len(records)
                result.add_reason("LAYOUT_CAPTURE_UNAVAILABLE")
                self._record_layout_safe_skip("LAYOUT_CAPTURE_UNAVAILABLE")
                result.status = "safe_skip"
                return result

            previous = deepcopy(self.config)
            captured: list[tuple[WorkspaceItem, WindowLayout]] = []
            for managed in records:
                _current, reason = self._layout_current_window(managed, snapshot)
                if reason is not None:
                    result.layout_safe_skip_count += 1
                    self.metrics.layout_safe_skip_count += 1
                    result.add_reason(reason)
                    self.metrics.record_reason(reason)
                    self._record_layout_safe_skip(reason)
                    continue
                item = self._layout_item(project, managed)
                if item is None:
                    result.layout_safe_skip_count += 1
                    self.metrics.layout_safe_skip_count += 1
                    result.add_reason("LAYOUT_IDENTITY_UNCONFIRMED")
                    self.metrics.record_reason("LAYOUT_IDENTITY_UNCONFIRMED")
                    self._record_layout_safe_skip("LAYOUT_IDENTITY_UNCONFIRMED")
                    continue
                try:
                    geometry = self.adapter.get_window_geometry(managed.window_id)
                except Exception as exc:
                    self._record_trouble(
                        "INTERNAL_EXCEPTION_CATEGORY",
                        {"exception_type": exception_category(exc)},
                    )
                    geometry = None
                if geometry is None or geometry.width <= 0 or geometry.height <= 0:
                    result.layout_safe_skip_count += 1
                    self.metrics.layout_safe_skip_count += 1
                    result.add_reason("LAYOUT_CAPTURE_UNAVAILABLE")
                    self.metrics.record_reason("LAYOUT_CAPTURE_UNAVAILABLE")
                    self._record_layout_safe_skip("LAYOUT_CAPTURE_UNAVAILABLE")
                    continue
                layout = geometry.to_layout()
                try:
                    layout.validate()
                except ValueError:
                    result.layout_safe_skip_count += 1
                    self.metrics.layout_safe_skip_count += 1
                    result.add_reason("LAYOUT_INVALID_GEOMETRY")
                    self.metrics.record_reason("LAYOUT_INVALID_GEOMETRY")
                    self._record_layout_safe_skip("LAYOUT_INVALID_GEOMETRY")
                    continue
                captured.append((item, layout))

            for item, layout in captured:
                item.layout = layout
                slot = next(
                    (candidate for candidate in project.slots if candidate.item_id == item.item_id),
                    None,
                )
                if slot is not None:
                    slot.layout = layout
                result.layout_saved_count += 1
                self.metrics.layout_saved_count += 1
                self.metrics.record_reason("LAYOUT_CAPTURE_OK")

            if captured:
                try:
                    self._persist()
                except ConfigError:
                    self.config = previous
                    raise
            if result.layout_safe_skip_count:
                result.status = "partial" if result.layout_saved_count else "safe_skip"
            return result

    def capture_current_layout(self, project_id: str) -> OperationResult:
        """Alias matching the UI action's descriptive wording."""

        return self.remember_layout(project_id)

    def _apply_saved_layouts(
        self,
        project: Project,
        result: OperationResult,
        target_item_id: str | None = None,
    ) -> OperationResult:
        candidates = [
            item
            for item in project.sorted_items()
            if item.item_type == "FOLDER"
            and item.enabled
            and item.layout is not None
            and item.layout.enabled
            and (target_item_id is None or item.item_id == target_item_id)
        ]
        if not candidates:
            return result
        try:
            snapshot, snapshot_ok = self._snapshot()
            work_areas = self.adapter.get_work_areas()
        except Exception as exc:
            self.metrics.record_internal_error()
            self._record_trouble(
                "INTERNAL_EXCEPTION_CATEGORY",
                {"exception_type": exception_category(exc)},
            )
            result.layout_safe_skip_count += len(candidates)
            self.metrics.layout_safe_skip_count += len(candidates)
            result.add_reason("LAYOUT_CAPTURE_UNAVAILABLE")
            self.metrics.record_reason("LAYOUT_CAPTURE_UNAVAILABLE")
            self._record_layout_safe_skip("LAYOUT_CAPTURE_UNAVAILABLE")
            result.status = "partial" if result.success_count else "safe_skip"
            return result
        if not snapshot_ok:
            result.layout_safe_skip_count += len(candidates)
            self.metrics.layout_safe_skip_count += len(candidates)
            result.add_reason("LAYOUT_CAPTURE_UNAVAILABLE")
            self.metrics.record_reason("LAYOUT_CAPTURE_UNAVAILABLE")
            self._record_layout_safe_skip("LAYOUT_CAPTURE_UNAVAILABLE")
            result.status = "partial" if result.success_count else "safe_skip"
            return result

        by_item = {
            managed.item_id: managed
            for managed in self.ownership.get(project.project_id, [])
            if managed.item_id
        }
        for item in candidates:
            managed = by_item.get(item.item_id)
            if managed is None:
                result.layout_safe_skip_count += 1
                self.metrics.layout_safe_skip_count += 1
                result.add_reason("LAYOUT_IDENTITY_UNCONFIRMED")
                self.metrics.record_reason("LAYOUT_IDENTITY_UNCONFIRMED")
                self._record_layout_safe_skip("LAYOUT_IDENTITY_UNCONFIRMED")
                continue
            _current, reason = self._layout_current_window(managed, snapshot)
            if reason is not None:
                result.layout_safe_skip_count += 1
                self.metrics.layout_safe_skip_count += 1
                result.add_reason(reason)
                self.metrics.record_reason(reason)
                self._record_layout_safe_skip(reason)
                continue
            result.layout_apply_attempt_count += 1
            self.metrics.layout_apply_attempt_count += 1
            normalized = normalize_for_work_areas(item.layout, work_areas)  # type: ignore[arg-type]
            if normalized.clamped:
                result.layout_clamp_count += 1
                self.metrics.layout_clamp_count += 1
            if normalized.reason_code != "LAYOUT_APPLY_OK":
                result.add_reason(normalized.reason_code)
                self.metrics.record_reason(normalized.reason_code)
            target = normalized.layout
            geometry = WindowGeometry(
                x=target.x,
                y=target.y,
                width=target.width,
                height=target.height,
                state=target.state,
                monitor_index=target.monitor_index,
                work_area=target.work_area,
            )
            try:
                applied: GeometryResult = self.adapter.set_window_geometry(
                    managed.window_id, geometry
                )
            except Exception as exc:
                self._record_trouble(
                    "INTERNAL_EXCEPTION_CATEGORY",
                    {"exception_type": exception_category(exc)},
                )
                applied = GeometryResult("failure", "LAYOUT_APPLY_FAILED")
            self.metrics.record_reason(applied.reason_code)
            if applied.outcome == "applied":
                result.layout_apply_ok_count += 1
                self.metrics.layout_apply_ok_count += 1
                result.add_reason("LAYOUT_APPLY_OK")
            elif applied.outcome == "safe_skip":
                result.layout_safe_skip_count += 1
                self.metrics.layout_safe_skip_count += 1
                result.add_reason(applied.reason_code)
                self._record_layout_safe_skip(applied.reason_code)
            else:
                result.failure_count += 1
                result.add_reason("LAYOUT_APPLY_FAILED")
            # Continue to the next Folder even when this one failed.
        if result.failure_count:
            result.status = "partial" if result.success_count else "failure"
        elif result.layout_safe_skip_count:
            result.status = "partial" if result.success_count else "safe_skip"
        return result

    def apply_saved_layouts(self, project_id: str) -> OperationResult:
        """Apply saved layouts to the selected set's owned matching windows."""

        with self._lock:
            project = self._find_project(project_id)
            return self._apply_saved_layouts(project, OperationResult("layout_apply", project_id))

    def close_active_workspace(self) -> OperationResult:
        with self._lock:
            active = self._active_project()
            if active is None:
                return OperationResult("close", status="noop")
            return self._close_project_workspace(active.project_id)

    def close_workspace(self, project_id: str) -> OperationResult:
        """Close only managed Explorer windows belonging to the selected set."""

        with self._lock:
            self._find_project(project_id)
            return self._close_project_workspace(project_id)

    def _close_project_workspace(self, project_id: str) -> OperationResult:
        self._record_trouble(
            "CLOSE_BEGIN",
            {"project_index": self._project_index(project_id)},
        )
        result = OperationResult("close", project_id)
        project = self._find_project(project_id)

        # 1. 選択作業セットの enabled FOLDER item target を正規化して closure target set を作る (REQ-021)
        closure_target_set: set[str] = set()
        target_to_original_path: dict[str, Path] = {}
        for item in project.items:
            if item.item_type == "FOLDER" and item.enabled and item.target:
                norm = normalize_location(item.target)
                if norm:
                    closure_target_set.add(norm)
                    if norm not in target_to_original_path:
                        target_to_original_path[norm] = Path(item.target)

        # 登録 Folder が 1 件もない場合
        if not closure_target_set:
            result.status = "noop"
            result.add_reason("CLOSE_TARGET_NOT_FOUND")
            self.metrics.record_reason("CLOSE_TARGET_NOT_FOUND")
            self._record_trouble(
                "CLOSE_END",
                {
                    "success_count": 0,
                    "failure_count": 0,
                    "safe_skip_count": 0,
                    "operation_status": result.status,
                },
            )
            return result

        # 2. fresh snapshot を取得 (REQ-020)
        try:
            snapshot_windows = self.adapter.snapshot()
        except Exception as exc:
            self.metrics.record_internal_error()
            self._record_trouble(
                "INTERNAL_EXCEPTION_CATEGORY",
                {"exception_type": exception_category(exc)},
            )
            snapshot_windows = []

        obs = self.adapter.snapshot_observation()
        if obs.shell_query_status != "SHELL_LOCATION_QUERY_OK":
            # REQ-050, REQ-100: Shell query failure/timeout時はfail-closedし無理にcloseしない
            result.status = "safe_skip"
            result.safe_skip_count += 1
            result.add_reason("CLOSE_SHELL_UNAVAILABLE")
            self.metrics.record_reason("CLOSE_SHELL_UNAVAILABLE")
            self._record_trouble(
                "CLOSE_SAFE_SKIP",
                {"reason_code": "CLOSE_SHELL_UNAVAILABLE"},
            )
            self._record_trouble(
                "CLOSE_END",
                {
                    "success_count": 0,
                    "failure_count": 0,
                    "safe_skip_count": result.safe_skip_count,
                    "operation_status": result.status,
                },
            )
            return result

        # 3. クローズ対象候補の収集
        targets_to_close: list[tuple[ExplorerWindow, Path]] = []
        seen_window_ids: set[str] = set()

        for window in snapshot_windows:
            if window.window_id in seen_window_ids:
                continue
            norm_loc = window.normalized_location
            all_norms = (
                [normalize_location(p) for p in window.all_locations]
                if window.all_locations
                else ([norm_loc] if norm_loc else [])
            )
            matched_targets = [t for t in all_norms if t and t in closure_target_set]

            if matched_targets:
                seen_window_ids.add(window.window_id)
                expected_p = target_to_original_path[matched_targets[0]]
                targets_to_close.append((window, expected_p))

        # さらに、当ツールで開いた ownership 内の window について:
        # snapshot 上に存在し、すでに別フォルダへ navigate しているものも検出する (REQ-083, REQ-094)
        for managed in self.ownership.get(project_id, []):
            if managed.window_id not in seen_window_ids:
                found = next(
                    (w for w in snapshot_windows if w.window_id == managed.window_id),
                    None,
                )
                if found is not None:
                    seen_window_ids.add(managed.window_id)
                    targets_to_close.append((found, Path(managed.expected_path)))

        if not targets_to_close:
            result.status = "noop"
            result.add_reason("CLOSE_TARGET_NOT_FOUND")
            self.metrics.record_reason("CLOSE_TARGET_NOT_FOUND")
            self._record_trouble(
                "CLOSE_END",
                {
                    "success_count": 0,
                    "failure_count": 0,
                    "safe_skip_count": 0,
                    "operation_status": result.status,
                },
            )
            return result

        # 4. 候補 window を閉じる
        closed_window_ids: set[str] = set()
        for window, expected_path in targets_to_close:
            self.metrics.close_request_count += 1
            try:
                close_result: CloseResult = self.adapter.close_if_matches(
                    window.window_id, expected_path
                )
            except Exception as exc:
                self.metrics.record_internal_error()
                self._record_trouble(
                    "INTERNAL_EXCEPTION_CATEGORY",
                    {"exception_type": exception_category(exc)},
                )
                close_result = CloseResult("failure", "INTERNAL_ERROR")

            self.metrics.record_reason(close_result.reason_code)
            if close_result.outcome == "closed":
                result.success_count += 1
                self.metrics.close_success_count += 1
                result.add_reason("CLOSE_TARGET_MATCHED")
                closed_window_ids.add(window.window_id)
            elif close_result.outcome == "safe_skip":
                result.safe_skip_count += 1
                self.metrics.close_safe_skip_count += 1
                result.add_reason(close_result.reason_code)
                self._record_trouble(
                    "CLOSE_SAFE_SKIP",
                    {"reason_code": close_result.reason_code},
                )
            else:
                result.failure_count += 1
                self.metrics.close_failure_count += 1
                result.add_reason(close_result.reason_code)

        # 5. ownership list の安全更新 (REQ-053, REQ-054)
        remaining_managed = [
            m
            for m in self.ownership.get(project_id, [])
            if m.window_id not in closed_window_ids
        ]
        self.ownership[project_id] = remaining_managed

        # 結果 status の設定
        if result.failure_count:
            result.status = "partial" if result.success_count else "failure"
        elif result.safe_skip_count:
            result.status = "partial" if result.success_count else "safe_skip"
        else:
            result.status = "success"

        self._record_trouble(
            "CLOSE_END",
            {
                "success_count": result.success_count,
                "failure_count": result.failure_count,
                "safe_skip_count": result.safe_skip_count,
                "operation_status": result.status,
            },
        )
        return result

    def switch_project(self, index: int) -> OperationResult:
        self._record_trouble(
            "SWITCH_BEGIN",
            {"project_index": max(0, int(index) + 1)},
        )
        try:
            return self._switch_project_impl(index)
        except Exception as exc:
            self._record_trouble(
                "INTERNAL_EXCEPTION_CATEGORY",
                {"exception_type": exception_category(exc)},
            )
            raise
        finally:
            self._record_trouble("SWITCH_END")

    def _switch_project_impl(self, index: int) -> OperationResult:
        with self._lock:
            target = self.config.projects[int(index)]
            if self.config.active_project_id == target.project_id:
                result = OperationResult("switch", target.project_id, status="noop")
                result.add_reason("SAME_PROJECT_NOOP")
                self.metrics.record_reason("SAME_PROJECT_NOOP")
                return result

            combined = OperationResult("switch", target.project_id)
            old_id = self.config.active_project_id
            if old_id is not None:
                combined.merge(self._close_project_workspace(old_id))
            previous = self.config.active_project_id
            self.config.active_project_id = target.project_id
            try:
                self._persist()
            except ConfigError as exc:
                self.config.active_project_id = previous
                combined.failure_count += 1
                combined.add_reason(exc.reason_code)
                combined.status = "partial" if combined.success_count else "failure"
                self.metrics.record_reason(exc.reason_code)
                return combined
            self.metrics.project_switch_count += 1
            open_result = self.open_workspace(target.project_id)
            combined.merge(open_result)
            if combined.failure_count:
                combined.status = "partial" if combined.success_count else "failure"
            elif combined.safe_skip_count:
                combined.status = "partial" if combined.success_count else "safe_skip"
            return combined

    # ----- diagnostics -----------------------------------------------------

    def build_diagnostic_report(self, session_duration_seconds: float) -> dict[str, object]:
        with self._lock:
            report = build_report(
                metrics=self.metrics,
                session_duration_seconds=session_duration_seconds,
                registered_project_count=len(self.config.projects),
                active_project_index=self.active_index_one_based,
                shell_adapter_available=self.shell_adapter_available,
                shell_reason_code=self.shell_reason_code,
            )
            return report

    def privacy_check(self, report: dict[str, object], canaries: Iterable[str] = ()) -> tuple[bool, tuple[str, ...]]:
        return privacy_self_check(report, canaries)

    def save_diagnostic_report(self, report: dict[str, object]) -> tuple[Path, Path]:
        return save_report_files(PROJECT_ROOT, report)

    def close_for_application_exit(self) -> None:
        """Do not touch Explorer windows implicitly when the app exits."""

        return None


__all__ = [
    "FakeExplorerAdapter",
    "FolderSlot",
    "ManagedExplorer",
    "OperationResult",
    "Project",
    "WorkspaceItem",
    "WorkspaceService",
]
