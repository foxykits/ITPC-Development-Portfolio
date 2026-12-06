"""Thirty-second privacy-safe diagnostics and its self-check."""

from __future__ import annotations

from dataclasses import dataclass, field
from collections import deque
from datetime import datetime
from pathlib import Path
import json
import os
import re
import tempfile
import threading
import time
from typing import Any, Iterable, Mapping

from .constants import APP_NAME, APP_VERSION, BUILD_ID, CONFIG_SCHEMA_VERSION, REASON_CODES


DIAGNOSTIC_FIELD_ORDER = (
    "app_name",
    "app_version",
    "config_schema_version",
    "session_duration_seconds",
    "app_instance_count",
    "registered_project_count",
    "active_project_index",
    "open_request_count",
    "open_success_count",
    "open_failure_count",
    "close_request_count",
    "close_success_count",
    "close_failure_count",
    "close_safe_skip_count",
    "project_switch_count",
    "duplicate_suppression_count",
    "layout_saved_count",
    "layout_apply_attempt_count",
    "layout_apply_ok_count",
    "layout_safe_skip_count",
    "layout_clamp_count",
    "shell_adapter_available",
    "shell_reason_code",
    "shell_query_count",
    "shell_query_elapsed_ms_total",
    "shell_query_status",
    "enumerated_hwnd_count",
    "shell_entry_count",
    "locatable_hwnd_count",
    "new_hwnd_count",
    "new_hwnd_with_location_count",
    "matching_target_count",
    "ownership_confirmed_count",
    "ownership_status",
    "internal_error_count",
    "event_reason_codes",
)
DIAGNOSTIC_ALLOWLIST = frozenset(DIAGNOSTIC_FIELD_ORDER)
_FORBIDDEN_KEY_TOKENS = (
    "path",
    "file",
    "folder",
    "basename",
    "username",
    "hostname",
    "pc_name",
    "ip",
    "mac",
    "serial",
    "product_key",
    "command_line",
    "clipboard",
    "title",
    "window",
    "monitor",
    "rect",
    "coordinate",
    "resolution",
    "workspace",
    "display",
    "member",
    "exception",
    "process_list",
    "document",
)
_FORBIDDEN_KEY_PHRASES = (
    "product_key",
    "command_line",
    "process_list",
)

TROUBLE_MAX_EVENTS = 1500
TROUBLE_EVENT_CODES = frozenset(
    {
        "TROUBLE_RECORD_STARTED",
        "TROUBLE_RECORD_STOPPED",
        "WORKSPACE_SELECTION_CHANGED",
        "OPEN_BEGIN",
        "OPEN_END",
        "SHELL_QUERY_BEGIN",
        "SHELL_QUERY_END",
        "OWNERSHIP_PROBE",
        "CLOSE_BEGIN",
        "CLOSE_END",
        "CLOSE_SAFE_SKIP",
        "LAYOUT_CAPTURE_BEGIN",
        "LAYOUT_CAPTURE_END",
        "LAYOUT_SAFE_SKIP",
        "SWITCH_BEGIN",
        "SWITCH_END",
        "DROP_EVENT",
        "INTERNAL_EXCEPTION_CATEGORY",
    }
)
TROUBLE_SAFE_EVENT_FIELDS = frozenset(
    {
        "project_index",
        "member_index",
        "success_count",
        "failure_count",
        "safe_skip_count",
        "duplicate_count",
        "layout_saved_count",
        "layout_apply_ok_count",
        "layout_safe_skip_count",
        "enumerated_hwnd_count",
        "shell_entry_count",
        "locatable_hwnd_count",
        "new_hwnd_count",
        "new_hwnd_with_location_count",
        "matching_target_count",
        "ownership_confirmed_count",
        "shell_query_elapsed_ms",
        "shell_query_status",
        "ownership_status",
        "reason_code",
        "operation_status",
        "exception_type",
    }
)
_TROUBLE_FIXED_FIELDS = frozenset(
    {
        "shell_query_status",
        "ownership_status",
        "reason_code",
        "operation_status",
        "exception_type",
    }
)
_TROUBLE_EXCEPTION_CATEGORIES = frozenset(
    {"OS_ERROR", "VALUE_ERROR", "TYPE_ERROR", "TIMEOUT", "CONFIG_ERROR", "UNKNOWN"}
)


@dataclass
class DiagnosticMetrics:
    """Counters collected in memory for one application session."""

    app_instance_count: int = 1
    open_request_count: int = 0
    open_success_count: int = 0
    open_failure_count: int = 0
    close_request_count: int = 0
    close_success_count: int = 0
    close_failure_count: int = 0
    close_safe_skip_count: int = 0
    project_switch_count: int = 0
    duplicate_suppression_count: int = 0
    layout_saved_count: int = 0
    layout_apply_attempt_count: int = 0
    layout_apply_ok_count: int = 0
    layout_safe_skip_count: int = 0
    layout_clamp_count: int = 0
    shell_query_count: int = 0
    shell_query_elapsed_ms_total: int = 0
    shell_query_status: str = "SHELL_LOCATION_QUERY_INTERNAL_ERROR"
    enumerated_hwnd_count: int = 0
    shell_entry_count: int = 0
    locatable_hwnd_count: int = 0
    new_hwnd_count: int = 0
    new_hwnd_with_location_count: int = 0
    matching_target_count: int = 0
    ownership_confirmed_count: int = 0
    ownership_status: str = "OPEN_OWNERSHIP_UNCONFIRMED"
    internal_error_count: int = 0
    event_reason_codes: list[str] = field(default_factory=list)

    def record_reason(self, reason_code: str) -> None:
        if reason_code not in REASON_CODES:
            reason_code = "INTERNAL_ERROR"
        if reason_code not in self.event_reason_codes:
            self.event_reason_codes.append(reason_code)

    def record_internal_error(self) -> None:
        self.internal_error_count += 1
        self.record_reason("INTERNAL_ERROR")

    def record_shell_observation(
        self,
        *,
        shell_query_status: str,
        shell_query_elapsed_ms: int,
        enumerated_hwnd_count: int,
        shell_entry_count: int,
        locatable_hwnd_count: int,
    ) -> None:
        self.shell_query_count += 1
        self.shell_query_elapsed_ms_total += max(0, int(shell_query_elapsed_ms))
        self.shell_query_status = shell_query_status
        self.enumerated_hwnd_count += max(0, int(enumerated_hwnd_count))
        self.shell_entry_count += max(0, int(shell_entry_count))
        self.locatable_hwnd_count += max(0, int(locatable_hwnd_count))
        self.record_reason(shell_query_status)

    def record_ownership_observation(
        self,
        *,
        new_hwnd_count: int,
        new_hwnd_with_location_count: int,
        matching_target_count: int,
        ownership_confirmed_count: int,
        ownership_status: str,
    ) -> None:
        self.new_hwnd_count += max(0, int(new_hwnd_count))
        self.new_hwnd_with_location_count += max(0, int(new_hwnd_with_location_count))
        self.matching_target_count += max(0, int(matching_target_count))
        self.ownership_confirmed_count += max(0, int(ownership_confirmed_count))
        self.ownership_status = ownership_status
        self.record_reason(ownership_status)


@dataclass
class DiagnosticSession:
    """A small state machine with an injectable clock for fast tests."""

    duration_seconds: float = 30.0
    state: str = "idle"
    started_at: float | None = None
    ended_at: float | None = None
    elapsed_seconds: float = 0.0

    def start(self, now: float | None = None) -> None:
        if self.state == "running":
            return
        clock = time.monotonic() if now is None else float(now)
        self.started_at = clock
        self.ended_at = None
        self.elapsed_seconds = 0.0
        self.state = "running"

    def tick(self, now: float | None = None) -> bool:
        if self.state != "running" or self.started_at is None:
            return self.state == "complete"
        clock = time.monotonic() if now is None else float(now)
        self.elapsed_seconds = max(0.0, clock - self.started_at)
        if self.elapsed_seconds >= self.duration_seconds:
            self.elapsed_seconds = float(self.duration_seconds)
            self.ended_at = clock
            self.state = "complete"
            return True
        return False

    def finish(self, now: float | None = None) -> None:
        if self.state == "running":
            clock = time.monotonic() if now is None else float(now)
            self.elapsed_seconds = float(self.duration_seconds)
            self.ended_at = clock
            self.state = "complete"


@dataclass(frozen=True)
class TroubleEvent:
    """One allowlist-only event in a bounded manual trouble recording."""

    elapsed_ms: int
    code: str
    fields: dict[str, int | str | bool] = field(default_factory=dict)


def exception_category(error: BaseException) -> str:
    """Map an internal exception to a fixed, non-sensitive category."""

    name = type(error).__name__
    if isinstance(error, TimeoutError):
        return "TIMEOUT"
    if name in {"OSError", "FileNotFoundError", "PermissionError"}:
        return "OS_ERROR"
    if name in {"ValueError", "JSONDecodeError"}:
        return "VALUE_ERROR"
    if name == "TypeError":
        return "TYPE_ERROR"
    if name == "ConfigError":
        return "CONFIG_ERROR"
    return "UNKNOWN"


class TroubleRecorder:
    """Manual, privacy-safe, bounded recorder for a Human repro session."""

    def __init__(self, max_events: int = TROUBLE_MAX_EVENTS) -> None:
        if not 100 <= int(max_events) <= 2000:
            raise ValueError("max_events must be between 100 and 2000")
        self.max_events = int(max_events)
        self._events: deque[TroubleEvent] = deque(maxlen=self.max_events)
        self._running = False
        self._started_at: float | None = None
        self._ended_at: float | None = None
        self._dropped = 0
        self._lock = threading.RLock()

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def event_count(self) -> int:
        with self._lock:
            return len(self._events)

    @property
    def dropped_count(self) -> int:
        with self._lock:
            return self._dropped

    def start(self, now: float | None = None) -> None:
        with self._lock:
            if self._running:
                return
            clock = time.monotonic() if now is None else float(now)
            self._events.clear()
            self._dropped = 0
            self._started_at = clock
            self._ended_at = None
            self._running = True
            self._append("TROUBLE_RECORD_STARTED", clock, {})

    def stop(self, now: float | None = None) -> None:
        with self._lock:
            if not self._running:
                return
            clock = time.monotonic() if now is None else float(now)
            self._append("TROUBLE_RECORD_STOPPED", clock, {})
            self._ended_at = clock
            self._running = False

    def elapsed_ms(self, now: float | None = None) -> int:
        with self._lock:
            if self._started_at is None:
                return 0
            clock = time.monotonic() if now is None else float(now)
            if not self._running and self._ended_at is not None:
                clock = self._ended_at
            return max(0, int(round((clock - self._started_at) * 1000)))

    def record(
        self,
        code: str,
        *,
        now: float | None = None,
        fields: Mapping[str, Any] | None = None,
    ) -> None:
        with self._lock:
            if not self._running:
                return
            safe_code = code if code in TROUBLE_EVENT_CODES else "INTERNAL_EXCEPTION_CATEGORY"
            safe_fields: dict[str, int | str | bool] = {}
            for key, value in (fields or {}).items():
                if key not in TROUBLE_SAFE_EVENT_FIELDS:
                    continue
                if key in _TROUBLE_FIXED_FIELDS:
                    if not isinstance(value, str):
                        continue
                    if key == "exception_type":
                        if value not in _TROUBLE_EXCEPTION_CATEGORIES:
                            continue
                    else:
                        safe_values = {
                            "shell_query_status": {
                                "SHELL_LOCATION_QUERY_OK",
                                "SHELL_LOCATION_QUERY_NO_POWERSHELL",
                                "SHELL_LOCATION_QUERY_TIMEOUT",
                                "SHELL_LOCATION_QUERY_NONZERO",
                                "SHELL_LOCATION_QUERY_JSON_INVALID",
                                "SHELL_LOCATION_QUERY_EMPTY",
                                "SHELL_LOCATION_QUERY_INTERNAL_ERROR",
                            },
                            "ownership_status": {
                                "OPEN_OWNERSHIP_CONFIRMED",
                                "OPEN_NEW_HWND_NOT_FOUND",
                                "OPEN_NEW_HWND_NO_LOCATION",
                                "OPEN_TARGET_NOT_MATCHED",
                                "OPEN_TOPLEVEL_REUSED_OR_UNCHANGED",
                                "OPEN_OWNERSHIP_UNCONFIRMED",
                                "OPEN_OWNERSHIP_WAIT_TIMEOUT",
                            },
                            "reason_code": set(REASON_CODES),
                            "operation_status": {"success", "failure", "partial", "safe_skip", "noop"},
                        }.get(key, set())
                        if value not in safe_values:
                            continue
                    safe_fields[key] = value
                elif isinstance(value, bool):
                    safe_fields[key] = value
                elif isinstance(value, int):
                    safe_fields[key] = max(0, int(value))
            clock = time.monotonic() if now is None else float(now)
            self._append(safe_code, clock, safe_fields)

    def _append(
        self,
        code: str,
        clock: float,
        fields: dict[str, int | str | bool],
    ) -> None:
        if len(self._events) >= self.max_events:
            self._dropped += 1
        self._events.append(
            TroubleEvent(
                elapsed_ms=self._elapsed_from(clock),
                code=code,
                fields=dict(fields),
            )
        )

    def _elapsed_from(self, clock: float) -> int:
        if self._started_at is None:
            return 0
        if not self._running and self._ended_at is not None:
            clock = self._ended_at
        return max(0, int(round((clock - self._started_at) * 1000)))

    def preview_lines(self) -> list[str]:
        with self._lock:
            lines = [
                f"app_name={APP_NAME}",
                f"app_version={APP_VERSION}",
                f"build_id={BUILD_ID}",
                f"events={len(self._events)}",
                f"dropped={self._dropped}",
                f"elapsed_ms={self._elapsed_from(time.monotonic())}",
            ]
            for event in self._events:
                suffix = ""
                if event.fields:
                    pairs = [
                        f"{key}={event.fields[key]}"
                        for key in sorted(event.fields)
                    ]
                    suffix = " | " + ", ".join(pairs)
                lines.append(f"+ {event.elapsed_ms:8d}ms {event.code}{suffix}")
            return lines

    def preview_text(self) -> str:
        return "\n".join(self.preview_lines()) + "\n"

    def privacy_self_check(
        self, canaries: Iterable[str] = ()
    ) -> tuple[bool, tuple[str, ...]]:
        text = self.preview_text()
        reasons: list[str] = []
        if re.search(r"(?i)(?:[A-Z]:\\|\\\\|https?://|file://)", text):
            reasons.append("FORBIDDEN_CONTENT")
        for canary in canaries:
            if canary and str(canary).lower() in text.lower():
                reasons.append("CANARY_PRESENT")
                break
        return not reasons, tuple(dict.fromkeys(reasons))

    def prepare_copy(
        self, canaries: Iterable[str] = ()
    ) -> tuple[bool, str, tuple[str, ...]]:
        text = self.preview_text()
        passed, reasons = self.privacy_self_check(canaries)
        return passed, text, reasons


def build_report(
    *,
    metrics: DiagnosticMetrics,
    session_duration_seconds: float,
    registered_project_count: int,
    active_project_index: int | None,
    shell_adapter_available: bool,
    shell_reason_code: str,
) -> dict[str, Any]:
    """Build a fresh allowlist-only report; never filter an arbitrary object."""

    report: dict[str, Any] = {
        "app_name": APP_NAME,
        "app_version": APP_VERSION,
        "config_schema_version": CONFIG_SCHEMA_VERSION,
        "session_duration_seconds": round(max(0.0, float(session_duration_seconds)), 3),
        "app_instance_count": int(metrics.app_instance_count),
        "registered_project_count": int(registered_project_count),
        "active_project_index": active_project_index,
        "open_request_count": int(metrics.open_request_count),
        "open_success_count": int(metrics.open_success_count),
        "open_failure_count": int(metrics.open_failure_count),
        "close_request_count": int(metrics.close_request_count),
        "close_success_count": int(metrics.close_success_count),
        "close_failure_count": int(metrics.close_failure_count),
        "close_safe_skip_count": int(metrics.close_safe_skip_count),
        "project_switch_count": int(metrics.project_switch_count),
        "duplicate_suppression_count": int(metrics.duplicate_suppression_count),
        "layout_saved_count": int(metrics.layout_saved_count),
        "layout_apply_attempt_count": int(metrics.layout_apply_attempt_count),
        "layout_apply_ok_count": int(metrics.layout_apply_ok_count),
        "layout_safe_skip_count": int(metrics.layout_safe_skip_count),
        "layout_clamp_count": int(metrics.layout_clamp_count),
        "shell_adapter_available": bool(shell_adapter_available),
        "shell_reason_code": (
            shell_reason_code if shell_reason_code in REASON_CODES else "INTERNAL_ERROR"
        ),
        "shell_query_count": int(metrics.shell_query_count),
        "shell_query_elapsed_ms_total": int(metrics.shell_query_elapsed_ms_total),
        "shell_query_status": (
            metrics.shell_query_status
            if metrics.shell_query_status in REASON_CODES
            else "SHELL_LOCATION_QUERY_INTERNAL_ERROR"
        ),
        "enumerated_hwnd_count": int(metrics.enumerated_hwnd_count),
        "shell_entry_count": int(metrics.shell_entry_count),
        "locatable_hwnd_count": int(metrics.locatable_hwnd_count),
        "new_hwnd_count": int(metrics.new_hwnd_count),
        "new_hwnd_with_location_count": int(metrics.new_hwnd_with_location_count),
        "matching_target_count": int(metrics.matching_target_count),
        "ownership_confirmed_count": int(metrics.ownership_confirmed_count),
        "ownership_status": (
            metrics.ownership_status
            if metrics.ownership_status in REASON_CODES
            else "OPEN_OWNERSHIP_UNCONFIRMED"
        ),
        "internal_error_count": int(metrics.internal_error_count),
        "event_reason_codes": list(metrics.event_reason_codes),
    }
    # The explicit key check is a guard against accidental future additions.
    if set(report) != DIAGNOSTIC_ALLOWLIST:
        raise ValueError("diagnostic allowlist mismatch")
    return report


def _iter_mapping_keys(value: object) -> Iterable[str]:
    if isinstance(value, dict):
        for key, child in value.items():
            yield str(key)
            yield from _iter_mapping_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from _iter_mapping_keys(child)


def privacy_self_check(
    report: dict[str, Any], canaries: Iterable[str] = ()
) -> tuple[bool, tuple[str, ...]]:
    """Check allowlisted keys and ensure supplied sensitive canaries are absent."""

    reasons: list[str] = []
    if set(report) != DIAGNOSTIC_ALLOWLIST:
        reasons.append("ALLOWLIST_MISMATCH")
    for key in _iter_mapping_keys(report):
        lower = key.lower()
        tokens = set(lower.split("_"))
        if any(token in tokens for token in _FORBIDDEN_KEY_TOKENS) or any(
            phrase in lower for phrase in _FORBIDDEN_KEY_PHRASES
        ):
            reasons.append("FORBIDDEN_FIELD")
            break
    serialized = json.dumps(report, ensure_ascii=False, sort_keys=True)
    for canary in canaries:
        if canary and str(canary).lower() in serialized.lower():
            reasons.append("CANARY_PRESENT")
            break
    return not reasons, tuple(dict.fromkeys(reasons))


def preview_text(report: dict[str, Any]) -> str:
    """Stable human-readable preview using only the shared report fields."""

    return "\n".join(
        f"{key}={json.dumps(report[key], ensure_ascii=False)}"
        for key in DIAGNOSTIC_FIELD_ORDER
    )


def _atomic_text_write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            Path(temp_name).unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def save_report_files(project_root: Path, report: dict[str, Any]) -> tuple[Path, Path]:
    """Save privacy-safe TXT and JSON files under this Project's diagnostics area."""

    passed, _reasons = privacy_self_check(report)
    if not passed:
        raise ValueError("privacy self-check failed")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    directory = Path(project_root) / "data" / "diagnostics"
    text_path = directory / f"diagnostic_report_{stamp}.txt"
    json_path = directory / f"diagnostic_report_{stamp}.json"
    # A same-second collision is harmless; use a deterministic numeric suffix
    # containing no user or folder name.
    suffix = 1
    while text_path.exists() or json_path.exists():
        suffix += 1
        text_path = directory / f"diagnostic_report_{stamp}_{suffix}.txt"
        json_path = directory / f"diagnostic_report_{stamp}_{suffix}.json"
    _atomic_text_write(text_path, preview_text(report) + "\n")
    _atomic_text_write(
        json_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    )
    return text_path, json_path
