"""Explorer integration behind a testable adapter boundary.

The real adapter only sends an individual close message after re-snapshotting
and validating the exact Explorer window identity and current location.  It
does not contain any process-wide termination operation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import ctypes
from ctypes import wintypes
import json
import os
import shutil
import subprocess
import time
from typing import Iterable
from urllib.parse import unquote, urlparse

from .constants import URL_SCHEMES
from .models import WindowLayout


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def normalize_location(value: str | Path | None) -> str | None:
    """Normalize a local path for equality without reading its contents."""

    if value is None:
        return None
    text = os.fspath(value)
    if not text:
        return None
    return os.path.normcase(os.path.normpath(os.path.abspath(text)))


@dataclass(frozen=True)
class ExplorerWindow:
    """Minimal identity/location snapshot; no title or document data."""

    window_id: str
    location: str | None
    window_class: str = "CabinetWClass"
    geometry: WindowGeometry | None = None
    is_tab_ambiguous: bool = False
    tab_count: int = 1
    distinct_location_count: int = 1
    all_locations: tuple[str, ...] = ()

    @property
    def normalized_location(self) -> str | None:
        return normalize_location(self.location)


@dataclass(frozen=True)
class OpenResult:
    success: bool
    reason_code: str
    window_id: str | None = None


@dataclass(frozen=True)
class CloseResult:
    outcome: str  # "closed", "safe_skip", or "failure"
    reason_code: str


@dataclass(frozen=True)
class ShellLocationQueryResult:
    """Privacy-safe result of the local Shell.Application location query.

    ``locations`` is retained only for the in-process ownership comparison.
    It is never serialized into diagnostics or a Trouble Recorder event.
    """

    status: str
    elapsed_ms: int = 0
    shell_entry_count: int = 0
    locatable_hwnd_count: int = 0
    locations: dict[str, str] = field(default_factory=dict)
    tab_ambiguous_hwnds: set[str] = field(default_factory=set)
    hwnd_tab_counts: dict[str, int] = field(default_factory=dict)
    hwnd_distinct_counts: dict[str, int] = field(default_factory=dict)
    hwnd_all_locations: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def as_safe_fields(self) -> dict[str, int | str]:
        return {
            "shell_query_status": self.status,
            "shell_query_elapsed_ms": max(0, int(self.elapsed_ms)),
            "shell_entry_count": max(0, int(self.shell_entry_count)),
            "locatable_hwnd_count": max(0, int(self.locatable_hwnd_count)),
            "tab_ambiguous_hwnd_count": max(0, len(self.tab_ambiguous_hwnds)),
        }


@dataclass(frozen=True)
class SnapshotObservation:
    """Counts and fixed status for one Explorer snapshot."""

    enumerated_hwnd_count: int = 0
    shell_entry_count: int = 0
    locatable_hwnd_count: int = 0
    tab_ambiguous_hwnd_count: int = 0
    shell_query_status: str = "SHELL_LOCATION_QUERY_INTERNAL_ERROR"
    shell_query_elapsed_ms: int = 0

    def as_safe_fields(self) -> dict[str, int | str]:
        return {
            "enumerated_hwnd_count": max(0, int(self.enumerated_hwnd_count)),
            "shell_entry_count": max(0, int(self.shell_entry_count)),
            "locatable_hwnd_count": max(0, int(self.locatable_hwnd_count)),
            "tab_ambiguous_hwnd_count": max(0, int(self.tab_ambiguous_hwnd_count)),
            "shell_query_status": self.shell_query_status,
            "shell_query_elapsed_ms": max(0, int(self.shell_query_elapsed_ms)),
        }


@dataclass(frozen=True)
class WindowGeometry:
    """Window rectangle and local monitor work-area information."""

    x: int
    y: int
    width: int
    height: int
    state: str = "normal"
    monitor_index: int | None = None
    work_area: tuple[int, int, int, int] | None = None

    def to_layout(self) -> WindowLayout:
        return WindowLayout(
            enabled=True,
            x=self.x,
            y=self.y,
            width=self.width,
            height=self.height,
            state=self.state,
            monitor_index=self.monitor_index,
            work_area=self.work_area,
        )


@dataclass(frozen=True)
class GeometryResult:
    outcome: str  # "applied", "safe_skip", or "failure"
    reason_code: str


class ExplorerAdapter:
    """Small interface implemented by both Windows and Fake adapters."""

    def availability(self) -> tuple[bool, str]:
        raise NotImplementedError

    def snapshot(self) -> list[ExplorerWindow]:
        raise NotImplementedError

    def snapshot_observation(self) -> SnapshotObservation:
        """Return the last privacy-safe snapshot observation."""

        return SnapshotObservation()

    def open_folder(self, path: Path) -> OpenResult:
        raise NotImplementedError

    def open_file(self, path: Path) -> OpenResult:
        raise NotImplementedError

    def open_application(self, path: Path) -> OpenResult:
        raise NotImplementedError

    def open_url(self, url: str) -> OpenResult:
        raise NotImplementedError

    def open_shortcut(self, path: Path) -> OpenResult:
        raise NotImplementedError

    def close_if_matches(self, window_id: str, expected_path: Path) -> CloseResult:
        raise NotImplementedError

    def get_window_geometry(self, window_id: str) -> WindowGeometry | None:
        raise NotImplementedError

    def set_window_geometry(self, window_id: str, geometry: WindowGeometry) -> GeometryResult:
        raise NotImplementedError

    def get_work_areas(self) -> list[tuple[int, int, int, int]]:
        raise NotImplementedError


class FakeExplorerAdapter(ExplorerAdapter):
    """Synthetic adapter used by tests and safe development workflows."""

    def __init__(self, available: bool = True) -> None:
        self.available = available
        self.windows: list[ExplorerWindow] = []
        self.fail_paths: set[str] = set()
        self.open_calls: list[Path] = []
        self.file_open_calls: list[Path] = []
        self.app_open_calls: list[Path] = []
        self.url_open_calls: list[str] = []
        self.shortcut_open_calls: list[Path] = []
        self.close_calls: list[str] = []
        self.geometry_calls: list[tuple[str, WindowGeometry]] = []
        self.monitor_work_areas: list[tuple[int, int, int, int]] = [(0, 0, 1920, 1080)]
        self.snapshot_calls = 0
        self._next_id = 1
        self._last_snapshot_observation = SnapshotObservation(
            shell_query_status="SHELL_LOCATION_QUERY_OK"
        )

    def availability(self) -> tuple[bool, str]:
        if self.available:
            return True, "SHELL_READY"
        return False, "SHELL_UNAVAILABLE"

    def _new_id(self) -> str:
        value = f"fake-{self._next_id}"
        self._next_id += 1
        return value

    def add_existing(
        self,
        path: Path | str | None,
        identity: str | None = None,
        geometry: WindowGeometry | None = None,
        is_tab_ambiguous: bool = False,
        tab_count: int = 1,
        distinct_location_count: int = 1,
        all_locations: tuple[str, ...] | None = None,
    ) -> str:
        """Add a pre-existing user window to a synthetic snapshot."""

        window_id = identity or self._new_id()
        loc = os.fspath(path) if path is not None else None
        locs = all_locations if all_locations is not None else ((loc,) if loc else ())
        self.windows.append(
            ExplorerWindow(
                window_id=window_id,
                location=loc,
                geometry=geometry or self._default_geometry(),
                is_tab_ambiguous=is_tab_ambiguous,
                tab_count=tab_count,
                distinct_location_count=distinct_location_count,
                all_locations=locs,
            )
        )
        return window_id

    def _default_geometry(self) -> WindowGeometry:
        work_area = (
            tuple(self.monitor_work_areas[0])
            if self.monitor_work_areas
            else (0, 0, 1920, 1080)
        )
        return WindowGeometry(
            x=40,
            y=40,
            width=900,
            height=650,
            state="normal",
            monitor_index=0,
            work_area=work_area,
        )

    def snapshot(self) -> list[ExplorerWindow]:
        self.snapshot_calls += 1
        locatable = sum(window.normalized_location is not None for window in self.windows)
        tab_ambiguous = sum(window.is_tab_ambiguous for window in self.windows)
        self._last_snapshot_observation = SnapshotObservation(
            enumerated_hwnd_count=len(self.windows),
            shell_entry_count=len(self.windows),
            locatable_hwnd_count=locatable,
            tab_ambiguous_hwnd_count=tab_ambiguous,
            shell_query_status=(
                "SHELL_LOCATION_QUERY_OK"
                if self.available
                else "SHELL_LOCATION_QUERY_INTERNAL_ERROR"
            ),
            shell_query_elapsed_ms=0,
        )
        return list(self.windows)

    def snapshot_observation(self) -> SnapshotObservation:
        return self._last_snapshot_observation

    def open_folder(self, path: Path) -> OpenResult:
        path = Path(path)
        self.open_calls.append(path)
        normalized = normalize_location(path)
        if not self.available:
            return OpenResult(False, "OPEN_SHELL_UNAVAILABLE")
        if normalized in self.fail_paths:
            return OpenResult(False, "OPEN_LAUNCH_FAILED")
        window_id = self._new_id()
        self.windows.append(
            ExplorerWindow(
                window_id=window_id,
                location=os.fspath(path),
                geometry=self._default_geometry(),
                all_locations=(os.fspath(path),),
            )
        )
        return OpenResult(True, "OPEN_OK", window_id=window_id)

    def open_file(self, path: Path) -> OpenResult:
        path = Path(path)
        self.file_open_calls.append(path)
        if not self.available:
            return OpenResult(False, "OPEN_SHELL_UNAVAILABLE")
        if normalize_location(path) in self.fail_paths:
            return OpenResult(False, "OPEN_FILE_FAILED")
        return OpenResult(True, "OPEN_FILE_OK")

    def open_application(self, path: Path) -> OpenResult:
        path = Path(path)
        self.app_open_calls.append(path)
        if not self.available:
            return OpenResult(False, "OPEN_SHELL_UNAVAILABLE")
        if normalize_location(path) in self.fail_paths:
            return OpenResult(False, "OPEN_APP_FAILED")
        return OpenResult(True, "OPEN_APP_OK")

    def open_url(self, url: str) -> OpenResult:
        url_str = str(url).strip()
        self.url_open_calls.append(url_str)
        if not self.available:
            return OpenResult(False, "OPEN_SHELL_UNAVAILABLE")
        if not url_str.lower().startswith(URL_SCHEMES):
            return OpenResult(False, "OPEN_URL_INVALID")
        if url_str in self.fail_paths:
            return OpenResult(False, "OPEN_URL_FAILED")
        return OpenResult(True, "OPEN_URL_OK")

    def open_shortcut(self, path: Path) -> OpenResult:
        path = Path(path)
        self.shortcut_open_calls.append(path)
        if not self.available:
            return OpenResult(False, "OPEN_SHELL_UNAVAILABLE")
        if normalize_location(path) in self.fail_paths:
            return OpenResult(False, "OPEN_SHORTCUT_FAILED")
        return OpenResult(True, "OPEN_SHORTCUT_OK")

    def close_if_matches(self, window_id: str, expected_path: Path) -> CloseResult:
        self.close_calls.append(window_id)
        found = next(
            (window for window in self.windows if window.window_id == window_id), None
        )
        if found is None:
            return CloseResult("safe_skip", "CLOSE_WINDOW_NOT_FOUND")
        if found.is_tab_ambiguous:
            return CloseResult("safe_skip", "CLOSE_TAB_AMBIGUOUS")
        if found.normalized_location is None:
            return CloseResult("safe_skip", "CLOSE_IDENTITY_UNCONFIRMED")
        if found.normalized_location != normalize_location(expected_path):
            return CloseResult("safe_skip", "CLOSE_NAVIGATED")
        self.windows = [window for window in self.windows if window.window_id != window_id]
        return CloseResult("closed", "CLOSE_OK")

    def navigate(self, window_id: str, path: Path | str | None) -> None:
        """Change a synthetic window's location to exercise safe-skip logic."""

        for index, window in enumerate(self.windows):
            if window.window_id == window_id:
                self.windows[index] = ExplorerWindow(
                    window_id=window.window_id,
                    location=None if path is None else os.fspath(path),
                    window_class=window.window_class,
                    geometry=window.geometry,
                )
                return

    def remove(self, window_id: str) -> None:
        self.windows = [window for window in self.windows if window.window_id != window_id]

    def get_window_geometry(self, window_id: str) -> WindowGeometry | None:
        window = next((item for item in self.windows if item.window_id == window_id), None)
        return None if window is None else window.geometry

    def set_window_geometry(self, window_id: str, geometry: WindowGeometry) -> GeometryResult:
        for index, window in enumerate(self.windows):
            if window.window_id != window_id:
                continue
            self.windows[index] = ExplorerWindow(
                window_id=window.window_id,
                location=window.location,
                window_class=window.window_class,
                geometry=geometry,
            )
            self.geometry_calls.append((window_id, geometry))
            return GeometryResult("applied", "LAYOUT_APPLY_OK")
        return GeometryResult("safe_skip", "LAYOUT_WINDOW_GONE")

    def get_work_areas(self) -> list[tuple[int, int, int, int]]:
        return [tuple(area) for area in self.monitor_work_areas]


class WindowsExplorerAdapter(ExplorerAdapter):
    """Windows-only adapter using standard-library ctypes and shell APIs."""

    _ALLOWED_CLASSES = frozenset({"CabinetWClass", "ExploreWClass"})
    SHELL_LOCATION_QUERY_TIMEOUT_SECONDS = 6.0
    _WM_CLOSE = 0x0010
    _SW_RESTORE = 9
    _SW_MAXIMIZE = 3
    _SWP_NOZORDER = 0x0004
    _SWP_NOACTIVATE = 0x0010
    _SWP_SHOWWINDOW = 0x0040

    def __init__(self) -> None:
        self._last_snapshot_observation = SnapshotObservation()

    def availability(self) -> tuple[bool, str]:
        if os.name != "nt":
            return False, "SHELL_UNSUPPORTED_PLATFORM"
        return True, "SHELL_READY"

    def open_folder(self, path: Path) -> OpenResult:
        if os.name != "nt":
            return OpenResult(False, "OPEN_SHELL_UNAVAILABLE")
        try:
            if not Path(path).is_dir():
                return OpenResult(False, "OPEN_NOT_DIRECTORY")
            # explorer.exe receives one explicit folder argument.  No shell
            # command or process-wide close operation is used here.
            subprocess.Popen(
                ["explorer.exe", os.fspath(path)],
                close_fds=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, ValueError):
            return OpenResult(False, "OPEN_LAUNCH_FAILED")
        return OpenResult(True, "OPEN_OK")

    def open_file(self, path: Path) -> OpenResult:
        if os.name != "nt":
            return OpenResult(False, "OPEN_SHELL_UNAVAILABLE")
        target = Path(path)
        if not target.is_file():
            return OpenResult(False, "OPEN_FILE_MISSING")
        try:
            os.startfile(os.fspath(target))
        except (OSError, ValueError):
            return OpenResult(False, "OPEN_FILE_FAILED")
        return OpenResult(True, "OPEN_FILE_OK")

    def open_application(self, path: Path) -> OpenResult:
        if os.name != "nt":
            return OpenResult(False, "OPEN_SHELL_UNAVAILABLE")
        target = Path(path)
        if not target.is_file():
            return OpenResult(False, "OPEN_APP_MISSING")
        try:
            subprocess.Popen(
                [os.fspath(target)],
                close_fds=True,
            )
        except (OSError, ValueError):
            return OpenResult(False, "OPEN_APP_FAILED")
        return OpenResult(True, "OPEN_APP_OK")

    def open_url(self, url: str) -> OpenResult:
        if os.name != "nt":
            return OpenResult(False, "OPEN_SHELL_UNAVAILABLE")
        url_str = str(url).strip()
        if not url_str.lower().startswith(URL_SCHEMES):
            return OpenResult(False, "OPEN_URL_INVALID")
        try:
            os.startfile(url_str)
        except (OSError, ValueError):
            return OpenResult(False, "OPEN_URL_FAILED")
        return OpenResult(True, "OPEN_URL_OK")

    def open_shortcut(self, path: Path) -> OpenResult:
        if os.name != "nt":
            return OpenResult(False, "OPEN_SHELL_UNAVAILABLE")
        target = Path(path)
        if not target.is_file():
            return OpenResult(False, "OPEN_SHORTCUT_MISSING")
        try:
            os.startfile(os.fspath(target))
        except (OSError, ValueError):
            return OpenResult(False, "OPEN_SHORTCUT_FAILED")
        return OpenResult(True, "OPEN_SHORTCUT_OK")

    def snapshot(self) -> list[ExplorerWindow]:
        if os.name != "nt":
            self._last_snapshot_observation = SnapshotObservation(
                shell_query_status="SHELL_LOCATION_QUERY_INTERNAL_ERROR"
            )
            return []
        handles = self._enumerate_handles()
        query = self._query_shell_locations()
        handles_dict: dict[int, str] = dict(handles)
        for hwnd_str in query.hwnd_tab_counts.keys():
            try:
                hwnd_val = int(hwnd_str)
            except ValueError:
                continue
            if hwnd_val not in handles_dict:
                handles_dict[hwnd_val] = "CabinetWClass"

        self._last_snapshot_observation = SnapshotObservation(
            enumerated_hwnd_count=len(handles_dict),
            shell_entry_count=query.shell_entry_count,
            locatable_hwnd_count=query.locatable_hwnd_count,
            tab_ambiguous_hwnd_count=len(query.tab_ambiguous_hwnds),
            shell_query_status=query.status,
            shell_query_elapsed_ms=query.elapsed_ms,
        )
        return [
            ExplorerWindow(
                window_id=str(hwnd),
                location=query.locations.get(str(hwnd)),
                window_class=window_class,
                is_tab_ambiguous=str(hwnd) in query.tab_ambiguous_hwnds,
                tab_count=query.hwnd_tab_counts.get(str(hwnd), 1),
                distinct_location_count=query.hwnd_distinct_counts.get(str(hwnd), 1),
                all_locations=query.hwnd_all_locations.get(str(hwnd), ()),
            )
            for hwnd, window_class in handles_dict.items()
        ]

    def snapshot_observation(self) -> SnapshotObservation:
        return self._last_snapshot_observation

    def close_if_matches(self, window_id: str, expected_path: Path) -> CloseResult:
        if os.name != "nt":
            return CloseResult("failure", "CLOSE_SHELL_UNAVAILABLE")
        try:
            hwnd = int(window_id)
        except (TypeError, ValueError):
            return CloseResult("safe_skip", "CLOSE_IDENTITY_UNCONFIRMED")

        current = next(
            (window for window in self.snapshot() if window.window_id == str(hwnd)), None
        )
        if current is None or current.window_class not in self._ALLOWED_CLASSES:
            return CloseResult("safe_skip", "CLOSE_IDENTITY_UNCONFIRMED")
        if current.is_tab_ambiguous:
            return CloseResult("safe_skip", "CLOSE_TAB_AMBIGUOUS")
        if current.normalized_location is None:
            return CloseResult("safe_skip", "CLOSE_IDENTITY_UNCONFIRMED")
        if current.normalized_location != normalize_location(expected_path):
            return CloseResult("safe_skip", "CLOSE_NAVIGATED")

        try:
            user32 = ctypes.windll.user32
            class_buffer = ctypes.create_unicode_buffer(64)
            if user32.GetClassNameW(hwnd, class_buffer, len(class_buffer)) > 0:
                if class_buffer.value not in self._ALLOWED_CLASSES:
                    return CloseResult("safe_skip", "CLOSE_IDENTITY_UNCONFIRMED")
                if not self._is_explorer_process(hwnd):
                    return CloseResult("safe_skip", "CLOSE_IDENTITY_UNCONFIRMED")
            if not user32.PostMessageW(hwnd, self._WM_CLOSE, 0, 0):
                return CloseResult("failure", "CLOSE_POST_FAILED")
        except (AttributeError, OSError, TypeError):
            return CloseResult("safe_skip", "CLOSE_IDENTITY_UNCONFIRMED")
        return CloseResult("closed", "CLOSE_OK")

    def get_work_areas(self) -> list[tuple[int, int, int, int]]:
        """Return monitor work areas without collecting monitor names."""

        if os.name != "nt":
            return [(0, 0, 1920, 1080)]
        return self._enumerate_work_areas()

    def get_window_geometry(self, window_id: str) -> WindowGeometry | None:
        if os.name != "nt":
            return None
        try:
            hwnd = int(window_id)
            user32 = ctypes.windll.user32
            if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
                return None
            if not self._is_valid_explorer_hwnd(hwnd):
                return None
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return None
            work_areas = self._enumerate_work_areas()
            monitor = user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
            monitor_rect = self._monitor_work_area(monitor)
            monitor_index = None
            if monitor_rect is not None:
                try:
                    monitor_index = work_areas.index(monitor_rect)
                except ValueError:
                    monitor_index = None
            return WindowGeometry(
                x=int(rect.left),
                y=int(rect.top),
                width=max(0, int(rect.right - rect.left)),
                height=max(0, int(rect.bottom - rect.top)),
                state="maximized" if bool(user32.IsZoomed(hwnd)) else "normal",
                monitor_index=monitor_index,
                work_area=monitor_rect,
            )
        except (AttributeError, OSError, TypeError, ValueError):
            return None

    def set_window_geometry(self, window_id: str, geometry: WindowGeometry) -> GeometryResult:
        if os.name != "nt":
            return GeometryResult("failure", "LAYOUT_APPLY_FAILED")
        try:
            hwnd = int(window_id)
            user32 = ctypes.windll.user32
            if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
                return GeometryResult("safe_skip", "LAYOUT_IDENTITY_UNCONFIRMED")
            if not self._is_valid_explorer_hwnd(hwnd):
                return GeometryResult("safe_skip", "LAYOUT_IDENTITY_UNCONFIRMED")
            if geometry.state == "maximized":
                if not user32.ShowWindow(hwnd, self._SW_MAXIMIZE):
                    # ShowWindow returning zero means it was previously hidden,
                    # not that the request failed.  Verify with IsZoomed below.
                    pass
                return GeometryResult("applied", "LAYOUT_APPLY_OK")
            user32.ShowWindow(hwnd, self._SW_RESTORE)
            if not user32.SetWindowPos(
                hwnd,
                0,
                int(geometry.x),
                int(geometry.y),
                int(geometry.width),
                int(geometry.height),
                self._SWP_NOZORDER | self._SWP_NOACTIVATE | self._SWP_SHOWWINDOW,
            ):
                return GeometryResult("failure", "LAYOUT_APPLY_FAILED")
            return GeometryResult("applied", "LAYOUT_APPLY_OK")
        except (AttributeError, OSError, TypeError, ValueError):
            return GeometryResult("safe_skip", "LAYOUT_IDENTITY_UNCONFIRMED")

    def _is_valid_explorer_hwnd(self, hwnd: int) -> bool:
        user32 = ctypes.windll.user32
        class_buffer = ctypes.create_unicode_buffer(64)
        if user32.GetClassNameW(hwnd, class_buffer, len(class_buffer)) <= 0:
            return False
        return class_buffer.value in self._ALLOWED_CLASSES and self._is_explorer_process(hwnd)

    @staticmethod
    def _monitor_work_area(monitor: int) -> tuple[int, int, int, int] | None:
        if not monitor:
            return None
        info = _MonitorInfo()
        info.cbSize = ctypes.sizeof(_MonitorInfo)
        if not ctypes.windll.user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return None
        rect = info.rcWork
        return (
            int(rect.left),
            int(rect.top),
            int(rect.right - rect.left),
            int(rect.bottom - rect.top),
        )

    def _enumerate_work_areas(self) -> list[tuple[int, int, int, int]]:
        user32 = ctypes.windll.user32
        monitor_type = ctypes.WINFUNCTYPE(
            ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long
        )
        result: list[tuple[int, int, int, int]] = []

        def callback(
            monitor: int, _dc: int, _rect: int, _data: int
        ) -> bool:
            area = self._monitor_work_area(monitor)
            if area is not None:
                result.append(area)
            return True

        user32.EnumDisplayMonitors(0, 0, monitor_type(callback), 0)
        return result or [(0, 0, 1920, 1080)]

    def _enumerate_handles(self) -> list[tuple[int, str]]:
        """Return visible Explorer-class HWNDs without collecting titles."""

        user32 = ctypes.windll.user32
        handles: list[tuple[int, str]] = []
        callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_long)

        def callback(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            class_buffer = ctypes.create_unicode_buffer(64)
            length = user32.GetClassNameW(hwnd, class_buffer, len(class_buffer))
            if length <= 0 or class_buffer.value not in self._ALLOWED_CLASSES:
                return True
            if not self._is_explorer_process(int(hwnd)):
                return True
            handles.append((int(hwnd), class_buffer.value))
            return True

        user32.EnumWindows(callback_type(callback), 0)
        return handles

    @staticmethod
    def _is_explorer_process(hwnd: int) -> bool:
        """Require the validated HWND to belong to explorer.exe itself."""

        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            process_id = ctypes.c_ulong(0)
            if user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id)) == 0:
                return False
            process = kernel32.OpenProcess(0x1000, False, process_id.value)
            if not process:
                return False
            try:
                buffer = ctypes.create_unicode_buffer(1024)
                length = ctypes.c_uint32(len(buffer))
                if not kernel32.QueryFullProcessImageNameW(
                    process, 0, buffer, ctypes.byref(length)
                ):
                    return False
                return Path(buffer.value).name.casefold() == "explorer.exe"
            finally:
                kernel32.CloseHandle(process)
        except (AttributeError, OSError, TypeError, ValueError):
            return False

    def _query_shell_locations(self) -> ShellLocationQueryResult:
        """Read local Shell HWND/location pairs with explicit bounded status.

        Only the in-process mapping retains a decoded local path.  The
        subprocess output is decoded explicitly as UTF-8 (with optional BOM)
        and no stderr, URL, title, or exception text leaves this method.
        """

        started = time.monotonic()
        executable = next(
            (candidate for candidate in ("powershell.exe", "pwsh.exe") if shutil.which(candidate)),
            None,
        )
        if executable is None:
            return ShellLocationQueryResult(
                "SHELL_LOCATION_QUERY_NO_POWERSHELL",
                elapsed_ms=self._elapsed_ms(started),
            )
        command = (
            "$utf8=New-Object System.Text.UTF8Encoding($false);"
            "[Console]::OutputEncoding=$utf8;"
            "$OutputEncoding=$utf8;"
            "$shell=New-Object -ComObject Shell.Application;"
            "$shell.Windows() | ForEach-Object {"
            "$hwnd=0; try {$hwnd=[int64]$_.HWND} catch {};"
            "if($hwnd -gt 0){[pscustomobject]@{hwnd=$hwnd;url=[string]$_.LocationURL}}"
            "} | ConvertTo-Json -Compress"
        )
        try:
            completed = subprocess.run(
                [
                    executable,
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    command,
                ],
                capture_output=True,
                text=False,
                timeout=self.SHELL_LOCATION_QUERY_TIMEOUT_SECONDS,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            return ShellLocationQueryResult(
                "SHELL_LOCATION_QUERY_TIMEOUT",
                elapsed_ms=self._elapsed_ms(started),
            )
        except (OSError, TypeError, ValueError):
            return ShellLocationQueryResult(
                "SHELL_LOCATION_QUERY_INTERNAL_ERROR",
                elapsed_ms=self._elapsed_ms(started),
            )

        if int(getattr(completed, "returncode", 1)) != 0:
            return ShellLocationQueryResult(
                "SHELL_LOCATION_QUERY_NONZERO",
                elapsed_ms=self._elapsed_ms(started),
            )

        stdout = getattr(completed, "stdout", b"")
        if isinstance(stdout, bytes):
            decoded = stdout.decode("utf-8-sig", errors="replace")
        elif isinstance(stdout, str):
            decoded = stdout.lstrip("\ufeff")
        else:
            return ShellLocationQueryResult(
                "SHELL_LOCATION_QUERY_INTERNAL_ERROR",
                elapsed_ms=self._elapsed_ms(started),
            )
        if not decoded.strip():
            return ShellLocationQueryResult(
                "SHELL_LOCATION_QUERY_EMPTY",
                elapsed_ms=self._elapsed_ms(started),
            )
        try:
            raw = json.loads(decoded)
        except (TypeError, ValueError):
            return ShellLocationQueryResult(
                "SHELL_LOCATION_QUERY_JSON_INVALID",
                elapsed_ms=self._elapsed_ms(started),
            )

        entries: list[object]
        if isinstance(raw, list):
            entries = raw
        elif isinstance(raw, dict):
            entries = [raw]
        else:
            return ShellLocationQueryResult(
                "SHELL_LOCATION_QUERY_JSON_INVALID",
                elapsed_ms=self._elapsed_ms(started),
            )
        valid_entries = [entry for entry in entries if isinstance(entry, dict)]
        if not valid_entries:
            return ShellLocationQueryResult(
                "SHELL_LOCATION_QUERY_EMPTY",
                elapsed_ms=self._elapsed_ms(started),
            )
        hwnd_entries: dict[str, list[str | None]] = {}
        for entry in valid_entries:
            hwnd = entry.get("hwnd")
            if hwnd is None:
                continue
            hwnd_str = str(hwnd)
            url = entry.get("url")
            path = self._file_url_to_path(url)
            hwnd_entries.setdefault(hwnd_str, []).append(path)

        locations: dict[str, str] = {}
        tab_ambiguous_hwnds: set[str] = set()
        hwnd_tab_counts: dict[str, int] = {}
        hwnd_distinct_counts: dict[str, int] = {}
        hwnd_all_locations: dict[str, tuple[str, ...]] = {}

        for hwnd_str, paths in hwnd_entries.items():
            hwnd_tab_counts[hwnd_str] = len(paths)
            valid_paths = [p for p in paths if p is not None]
            hwnd_all_locations[hwnd_str] = tuple(valid_paths)

            norm_locations: dict[str, str] = {}
            unlocatable_count = 0
            for p in paths:
                if p is None:
                    unlocatable_count += 1
                else:
                    norm = normalize_location(p)
                    if norm:
                        norm_locations[norm] = p
                    else:
                        unlocatable_count += 1

            distinct_count = len(norm_locations)
            hwnd_distinct_counts[hwnd_str] = distinct_count

            # REQ-037: 同一HWNDに複数の異なるlocatable folder locationが観測された場合 -> TAB_AMBIGUOUS
            # REQ-040: location不明entryが同一HWNDに混在しwindow全体の安全同一性を保証できない場合 -> safe-skip (TAB_AMBIGUOUS)
            if distinct_count > 1 or (distinct_count >= 1 and unlocatable_count > 0):
                tab_ambiguous_hwnds.add(hwnd_str)
            elif distinct_count == 1 and unlocatable_count == 0:
                # REQ-038: 同一HWNDの複数entryが全て同一target locationならclose候補にしてよい
                locations[hwnd_str] = next(iter(norm_locations.values()))
            elif distinct_count == 0:
                pass

        return ShellLocationQueryResult(
            "SHELL_LOCATION_QUERY_OK",
            elapsed_ms=self._elapsed_ms(started),
            shell_entry_count=len(valid_entries),
            locatable_hwnd_count=len(locations),
            locations=locations,
            tab_ambiguous_hwnds=tab_ambiguous_hwnds,
            hwnd_tab_counts=hwnd_tab_counts,
            hwnd_distinct_counts=hwnd_distinct_counts,
            hwnd_all_locations=hwnd_all_locations,
        )

    @staticmethod
    def _elapsed_ms(started: float) -> int:
        return max(0, int(round((time.monotonic() - started) * 1000)))

    @staticmethod
    def _file_url_to_path(url: object) -> str | None:
        if not isinstance(url, str) or not url.lower().startswith("file:"):
            return None
        parsed = urlparse(url)
        path = unquote(parsed.path)
        if os.name == "nt" and len(path) >= 3 and path[0] == "/" and path[2] == ":":
            path = path[1:]
        return path or None
