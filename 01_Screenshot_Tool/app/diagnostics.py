"""Screenshot Preset privacy-safe diagnostics V0.1.

Only fixed allowlisted metadata is accepted. No image, clipboard, path, filename,
user/machine identity, network identity, process list, or other-app text is read.
"""
from collections import Counter, deque
import ctypes
from ctypes import wintypes
import datetime
import json
import os
import platform
import re
import struct
import sys
import threading
import time
import uuid


SCHEMA_VERSION = "0.1"
APP_NAME = "Screenshot Preset"
APP_VERSION = "0.1"
PRE_ROLL_SECONDS = 30
RING_MAX_EVENTS = 2000

EVENT_FIELDS = {
    "reason_code", "role", "frame_id", "window_id", "hwnd", "success",
    "requested_affinity", "effective_affinity", "last_error", "count",
    "generation", "timeout_ms", "valid", "capture_id", "backend",
    "duration_ms", "width", "height", "self_overlap_count",
    "wda_applied_count", "temp_hide_count", "temp_hide_used",
    "fallback_used", "wait_ms", "result_width", "result_height",
    "exception_type", "first_owner", "another_instance_detected",
    "instance_count", "accepted", "rejected", "reapplied",
    "restore_failure_count", "visible", "pre_roll",
    "delay_seconds", "remaining_seconds",
    "trigger",
    "x", "y", "target_classification", "rect_source",
}

COUNTER_NAMES = {
    "hook_install_attempt_count", "hook_install_success_count", "hook_uninstall_count",
    "hook_callback_count", "raw_right_button_down_count", "raw_right_button_up_count",
    "toggle_candidate_count", "debounce_accepted_count", "debounce_rejected_count",
    "actual_toggle_execution_count", "frame_create_count", "frame_destroy_count",
    "frame_show_count", "frame_hide_count", "timer_schedule_count",
    "timer_cancel_count", "timer_fire_count", "wda_apply_attempt_count",
    "wda_set_success_count", "wda_get_success_count", "wda_effective_match_count",
    "wda_refresh_count", "capture_request_count", "bitblt_success_count",
    "bitblt_failure_count", "temporary_hide_count", "restore_failure_count",
    "hwnd_recreation_count", "capture_request_accepted_count",
    "capture_request_queued_count", "capture_request_started_count",
    "capture_request_completed_count", "capture_request_failed_count",
    "capture_queue_full_rejected_count",
}

FORBIDDEN_FIELD_PARTS = (
    "path", "filename", "file_name", "basename", "username", "user_name",
    "computer_name", "hostname", "ip_address", "mac_address", "email",
    "serial", "command_line", "clipboard", "window_title", "document_title",
)

TEXT_CHECKS = {
    "WINDOWS_ABSOLUTE_PATH": re.compile(r"(?i)(?:^|[\s\"'])[A-Z]:[\\/]"),
    "UNC_PATH": re.compile(r"\\\\[^\\\s]+\\[^\\\s]+"),
    "EMAIL": re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b"),
    "IP_ADDRESS": re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
    "MAC_ADDRESS": re.compile(r"(?i)\b(?:[0-9A-F]{2}[:-]){5}[0-9A-F]{2}\b"),
}


def _safe_token(value, default="UNKNOWN"):
    text = str(value or default)
    return text if re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", text) else default


def _safe_value(key, value):
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value
    if key in {
        "reason_code", "role", "frame_id", "window_id", "capture_id", "backend",
        "exception_type", "trigger", "target_classification", "rect_source",
    }:
        return _safe_token(value)
    return None


class PrivacySafeDiagnostics:
    def __init__(self, tk_version="unknown", tcl_version="unknown", ring_max=RING_MAX_EVENTS):
        self.instance_id = uuid.uuid4().hex[:12]
        self.process_start_wall = datetime.datetime.now().astimezone()
        self.process_start_mono = time.monotonic()
        self.tk_version = _safe_token(tk_version)
        self.tcl_version = _safe_token(tcl_version)
        self.ring = deque(maxlen=max(1, int(ring_max)))
        self.session_events = []
        self.session_active = False
        self.session_start_mono = None
        self.session_start_wall = None
        self.session_end_mono = None
        self.session_end_wall = None
        self.counters = Counter()
        self._lock = threading.Lock()
        self._capture_sequence = 0
        self._known_hwnds = {}
        self._timer_generations = set()
        self._mutex_handle = None
        self._instance_observation = self._observe_instance_mutex()
        self.record("APP_INSTANCE", reason_code="OK", **self._instance_observation)

    def _observe_instance_mutex(self):
        result = {"first_owner": True, "another_instance_detected": False}
        if os.name != "nt":
            return result
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            handle = kernel32.CreateMutexW(None, False, "Local\\ScreenshotPresetDiagnosticV01")
            already_exists = int(kernel32.GetLastError()) == 183
            self._mutex_handle = handle
            result = {"first_owner": not already_exists, "another_instance_detected": already_exists}
        except Exception:
            pass
        return result

    def shutdown(self):
        if self._mutex_handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self._mutex_handle)
            except Exception:
                pass
            self._mutex_handle = None

    def increment(self, name, amount=1):
        if name in COUNTER_NAMES:
            with self._lock:
                self.counters[name] += int(amount)

    def record(self, event, **fields):
        now_mono = time.monotonic()
        item = {
            "event": _safe_token(event),
            "monotonic_ms": round((now_mono - self.process_start_mono) * 1000, 3),
        }
        for key, value in fields.items():
            if key not in EVENT_FIELDS:
                continue
            safe = _safe_value(key, value)
            if safe is not None:
                item[key] = safe
        with self._lock:
            self.ring.append(item)
            if self.session_active:
                self.session_events.append(dict(item))
        return item

    def record_hwnd(self, role, hwnd, visible, success=True):
        role = _safe_token(role)
        numeric = int(hwnd or 0)
        previous = self._known_hwnds.get(role)
        recreated = previous not in (None, numeric)
        if recreated:
            self.increment("hwnd_recreation_count")
        if numeric:
            self._known_hwnds[role] = numeric
        self.record(
            "HWND_STATE", role=role, hwnd=numeric, visible=bool(visible), success=bool(success),
            reason_code="OK" if success else "HWND_NOT_FOUND", reapplied=recreated,
        )

    def record_timer_schedule(self, generation, timeout_ms):
        duplicate = generation in self._timer_generations
        self._timer_generations.add(generation)
        self.increment("timer_schedule_count")
        self.record(
            "AUTOHIDE_TIMER_SCHEDULE", generation=generation, timeout_ms=timeout_ms,
            reason_code="AUTOHIDE_DUPLICATE_TIMER" if duplicate else "OK",
        )

    def next_capture_id(self):
        with self._lock:
            self._capture_sequence += 1
            return f"CAP{self._capture_sequence}"

    def start(self):
        now = time.monotonic()
        with self._lock:
            cutoff_ms = (now - self.process_start_mono - PRE_ROLL_SECONDS) * 1000
            pre = [dict(item, pre_roll=True) for item in self.ring if item["monotonic_ms"] >= cutoff_ms]
            self.session_events = pre
            self.session_active = True
            self.session_start_mono = now
            self.session_start_wall = datetime.datetime.now().astimezone()
            self.session_end_mono = None
            self.session_end_wall = None
        self.record("DIAGNOSTIC_START", reason_code="OK")

    def stop(self):
        self.record("DIAGNOSTIC_END", reason_code="OK")
        with self._lock:
            self.session_active = False
            self.session_end_mono = time.monotonic()
            self.session_end_wall = datetime.datetime.now().astimezone()
        return self.build_payload()

    def _display_info(self):
        result = []
        if os.name != "nt":
            return result
        try:
            user32 = ctypes.windll.user32
            callback_type = ctypes.WINFUNCTYPE(
                wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                ctypes.POINTER(wintypes.RECT), wintypes.LPARAM,
            )
            def callback(_monitor, _dc, rect_ptr, _data):
                rect = rect_ptr.contents
                result.append({
                    "x": int(rect.left), "y": int(rect.top),
                    "width": int(rect.right - rect.left), "height": int(rect.bottom - rect.top),
                })
                return True
            user32.EnumDisplayMonitors(None, None, callback_type(callback), 0)
        except Exception:
            return []
        return result

    def _windows_info(self):
        info = {"os_major": 0, "os_minor": 0, "windows_build": 0, "dpi_awareness": -1, "system_dpi": 0, "dwm_composition": False}
        if os.name != "nt":
            return info
        try:
            version = sys.getwindowsversion()
            info.update(os_major=version.major, os_minor=version.minor, windows_build=version.build)
        except Exception:
            pass
        try:
            user32 = ctypes.windll.user32
            context = user32.GetThreadDpiAwarenessContext()
            info["dpi_awareness"] = int(user32.GetAwarenessFromDpiAwarenessContext(context))
            info["system_dpi"] = int(user32.GetDpiForSystem())
        except Exception:
            pass
        try:
            enabled = wintypes.BOOL()
            if ctypes.windll.dwmapi.DwmIsCompositionEnabled(ctypes.byref(enabled)) == 0:
                info["dwm_composition"] = bool(enabled.value)
        except Exception:
            pass
        return info

    def _process_metrics(self):
        metrics = {"cpu_time_ms": 0, "memory_working_set_bytes": 0, "thread_count": threading.active_count()}
        if os.name != "nt":
            return metrics
        try:
            creation = wintypes.FILETIME(); exit_time = wintypes.FILETIME()
            kernel = wintypes.FILETIME(); user = wintypes.FILETIME()
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.kernel32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_time), ctypes.byref(kernel), ctypes.byref(user)):
                value = lambda ft: (ft.dwHighDateTime << 32) | ft.dwLowDateTime
                metrics["cpu_time_ms"] = round((value(kernel) + value(user)) / 10000, 3)
            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
            pmc = PMC(); pmc.cb = ctypes.sizeof(PMC)
            if ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                metrics["memory_working_set_bytes"] = int(pmc.WorkingSetSize)
        except Exception:
            pass
        return metrics

    def system_snapshot(self):
        displays = self._display_info()
        result = {
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
            "diagnostic_schema_version": SCHEMA_VERSION,
            "pid": os.getpid(),
            "process_start_time": self.process_start_wall.isoformat(timespec="seconds"),
            "python_version": platform.python_version(),
            "tk_version": self.tk_version,
            "tcl_version": self.tcl_version,
            "process_architecture_bits": struct.calcsize("P") * 8,
            "display_count": len(displays),
            "monitor_geometry": displays,
        }
        result.update(self._windows_info())
        result.update(self._process_metrics())
        return result

    def build_payload(self, app_state=None):
        end_mono = self.session_end_mono or time.monotonic()
        start_mono = self.session_start_mono or end_mono
        start_wall = self.session_start_wall or datetime.datetime.now().astimezone()
        end_wall = self.session_end_wall or datetime.datetime.now().astimezone()
        safe_app_state = {}
        for key in ("app_instance_count", "capture_frame_instance_count", "self_top_level_count"):
            value = (app_state or {}).get(key)
            if isinstance(value, int):
                safe_app_state[key] = value
        with self._lock:
            events = [dict(item) for item in self.session_events]
            counters = {name: int(self.counters.get(name, 0)) for name in sorted(COUNTER_NAMES)}
        warnings = []
        if self._instance_observation.get("another_instance_detected"):
            warnings.append("MULTIPLE_APP_INSTANCE_DETECTED")
        if safe_app_state.get("capture_frame_instance_count", 0) > 1:
            warnings.append("MULTIPLE_FRAME_INSTANCE_DETECTED")
        warning_markers = ("FAILED", "MISMATCH", "MULTIPLE", "DUPLICATE", "EXCEPTION")
        warnings.extend(sorted({
            item["reason_code"] for item in events
            if any(marker in item.get("reason_code", "") for marker in warning_markers)
        }))
        return {
            "schema_version": SCHEMA_VERSION,
            "system": self.system_snapshot(),
            "session": {
                "diagnostic_start_time": start_wall.isoformat(timespec="seconds"),
                "diagnostic_end_time": end_wall.isoformat(timespec="seconds"),
                "duration_ms": round(max(0.0, end_mono - start_mono) * 1000, 3),
                "instance_id": self.instance_id,
            },
            "app_state": safe_app_state,
            "instance_observation": dict(self._instance_observation),
            "counters": counters,
            "warnings": list(dict.fromkeys(warnings)),
            "events": events,
        }

    @staticmethod
    def privacy_check(payload_or_text):
        violations = set()
        def inspect(value, key=""):
            lowered = key.lower()
            if any(part in lowered for part in FORBIDDEN_FIELD_PARTS):
                violations.add("FORBIDDEN_FIELD")
            if isinstance(value, dict):
                for child_key, child in value.items():
                    inspect(child, str(child_key))
            elif isinstance(value, list):
                for child in value:
                    inspect(child, key)
            elif isinstance(value, str):
                for category, pattern in TEXT_CHECKS.items():
                    if pattern.search(value):
                        violations.add(category)
        inspect(payload_or_text)
        return sorted(violations)

    def render_text(self, payload):
        counters = payload["counters"]
        state = payload["app_state"]
        lines = [
            "SCREENSHOT PRESET PRIVACY-SAFE DIAGNOSTIC",
            "",
            "DIAGNOSTIC SUMMARY",
            f"App instances: {state.get('app_instance_count', 0)}",
            f"CaptureFrame instances: {state.get('capture_frame_instance_count', 0)}",
            f"Hook installs: {counters['hook_install_success_count']}",
            f"Raw right button down: {counters['raw_right_button_down_count']}",
            f"Raw right button up: {counters['raw_right_button_up_count']}",
            f"Accepted right clicks: {counters['debounce_accepted_count']}",
            f"Rejected right clicks: {counters['debounce_rejected_count']}",
            f"Capture requests: {counters['capture_request_count']}",
            f"Capture accepted: {counters['capture_request_accepted_count']}",
            f"Capture queued: {counters['capture_request_queued_count']}",
            f"Capture started: {counters['capture_request_started_count']}",
            f"Capture completed: {counters['capture_request_completed_count']}",
            f"Capture failed: {counters['capture_request_failed_count']}",
            f"Capture queue-full rejected: {counters['capture_queue_full_rejected_count']}",
            f"WDA set success: {counters['wda_set_success_count']}/{counters['wda_apply_attempt_count']}",
            f"WDA effective 0x11: {counters['wda_effective_match_count']}",
            f"BitBlt success: {counters['bitblt_success_count']}",
            "Warnings: " + (", ".join(payload["warnings"]) if payload["warnings"] else "NONE"),
            "",
            "SYSTEM",
        ]
        for key, value in payload["system"].items():
            lines.append(f"{key}: {json.dumps(value, ensure_ascii=False, separators=(',', ':'))}")
        lines.extend(["", "EVENT TIMELINE"])
        base_ms = payload["events"][0]["monotonic_ms"] if payload["events"] else 0
        for item in payload["events"]:
            relative = int(round(item["monotonic_ms"] - base_ms))
            details = " ".join(
                f"{key}={value}" for key, value in item.items()
                if key not in {"event", "monotonic_ms", "pre_roll"}
            )
            prefix = "PRE " if item.get("pre_roll") else ""
            lines.append(f"{prefix}+{relative:06d}ms {item['event']} {details}".rstrip())
        return "\n".join(lines) + "\n"

    def make_snapshot(self, app_state=None, payload=None):
        payload = dict(payload) if payload is not None else self.build_payload(app_state)
        if app_state is not None:
            payload["app_state"] = {
                key: int(value) for key, value in app_state.items()
                if key in {"app_instance_count", "capture_frame_instance_count", "self_top_level_count"}
                and isinstance(value, int)
            }
            warnings = list(payload.get("warnings", []))
            if payload["app_state"].get("capture_frame_instance_count", 0) > 1:
                warnings.append("MULTIPLE_FRAME_INSTANCE_DETECTED")
            payload["warnings"] = list(dict.fromkeys(warnings))
        text = self.render_text(payload)
        json_text = json.dumps(payload, ensure_ascii=False, indent=2)
        violations = sorted(set(self.privacy_check(payload) + self.privacy_check(text) + self.privacy_check(json_text)))
        return payload, text, json_text, violations

    def save_prebuilt_snapshot(self, diagnostics_dir, payload, text, json_text, violations=None, save_txt=True, save_json=False):
        checked = sorted(set(
            list(violations or []) + self.privacy_check(payload) +
            self.privacy_check(text) + self.privacy_check(json_text)
        ))
        if checked:
            return {"success": False, "reason_code": "PRIVACY_CHECK_FAILED", "violations": checked}
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        written = []
        try:
            if save_txt:
                path = os.path.join(diagnostics_dir, f"screenshot_diagnostic_{stamp}.txt")
                self._atomic_write_text(path, text)
                written.append(path)
            if save_json:
                path = os.path.join(diagnostics_dir, f"screenshot_diagnostic_{stamp}.json")
                self._atomic_write_text(path, json_text + "\n")
                written.append(path)
        except Exception as exc:
            return {"success": False, "reason_code": "DIAGNOSTIC_SAVE_FAILED", "exception_type": _safe_token(type(exc).__name__)}
        return {"success": True, "reason_code": "OK", "written": written}

    @staticmethod
    def _atomic_write_text(path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp = path + ".tmp"
        with open(temp, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)

    def save_snapshot(self, diagnostics_dir, app_state=None, save_txt=True, save_json=False):
        payload, text, json_text, violations = self.make_snapshot(app_state)
        result = self.save_prebuilt_snapshot(
            diagnostics_dir, payload, text, json_text, violations,
            save_txt=save_txt, save_json=save_json,
        )
        if result.get("success"):
            result["payload"] = payload
        return result
