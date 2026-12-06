import tkinter as tk
from tkinter import ttk, filedialog, messagebox, colorchooser, scrolledtext
import ctypes
from ctypes import wintypes
import os
import sys
import json
import time
import datetime
import threading
import shutil
import subprocess
import base64
import unicodedata
import copy
from collections import deque
from functools import cmp_to_key

from diagnostics import PrivacySafeDiagnostics


class _NullDiagnostics:
    """分離テスト等で__init__を通らないオブジェクト向けの無作用代替。"""
    def increment(self, *args, **kwargs):
        return None

    def record(self, *args, **kwargs):
        return None

    def record_hwnd(self, *args, **kwargs):
        return None

    def record_timer_schedule(self, *args, **kwargs):
        return None

    def next_capture_id(self):
        return "CAP0"


_NULL_DIAGNOSTICS = _NullDiagnostics()

# -------------------------------------------------------------
# 1. 高DPI対応（Windowsの拡大縮小設定による座標ズレを防止）
# -------------------------------------------------------------
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

# -------------------------------------------------------------
# 2. パス解決: app と data の分離（既存データ自動引き継ぎ対応）
# -------------------------------------------------------------
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))

# 自身が app フォルダ内にある場合は親ディレクトリをルートとし、data/ を参照
if os.path.basename(CURRENT_DIR).lower() == "app":
    ROOT_DIR = os.path.dirname(CURRENT_DIR)
    DATA_DIR = os.path.join(ROOT_DIR, "data")
else:
    ROOT_DIR = CURRENT_DIR
    DATA_DIR = os.path.join(ROOT_DIR, "data")

os.makedirs(DATA_DIR, exist_ok=True)
DEFAULT_CAPTURE_DIR = os.path.join(DATA_DIR, "captures")
PRESETS_FILE = os.path.join(DATA_DIR, "presets.json")
APP_STATE_FILE = os.path.join(DATA_DIR, "app_state.json")
PRESET_BACKUP_DIR = os.path.join(DATA_DIR, "preset_backups")
PRESET_BACKUP_LIMIT = 100
DIAGNOSTICS_DIR = os.path.join(ROOT_DIR, "diagnostics")
CAPTURE_PENDING_LIMIT = 16
CAPTURE_TRIGGER_VALUES = frozenset({"ALT_S", "BUTTON", "FRAME_BUTTON", "TIMER", "OTHER"})

# 既存データ移行（同一階層またはルート階層に旧ファイルがあり、data/ にまだ無い場合）
for old_file, new_file in [
    (os.path.join(ROOT_DIR, "presets.json"), PRESETS_FILE),
    (os.path.join(ROOT_DIR, "app_state.json"), APP_STATE_FILE),
]:
    if os.path.exists(old_file) and not os.path.exists(new_file) and old_file != new_file:
        try:
            shutil.copy2(old_file, new_file)
        except Exception as e:
            print(f"データ移行スキップ: {e}")


# -------------------------------------------------------------
# 2.5 二重起動防止ガード（Single Instance Guard）
# -------------------------------------------------------------
class SingleInstanceGuard:
    MUTEX_NAME = r"Local\ScreenshotPreset_V01_SingleInstance"

    def __init__(self, mutex_name=None):
        self.mutex_name = mutex_name or self.MUTEX_NAME
        self.mutex = None
        self.is_acquired = False

    def acquire(self) -> bool:
        kernel32 = ctypes.windll.kernel32
        ERROR_ALREADY_EXISTS = 183
        self.mutex = kernel32.CreateMutexW(None, False, self.mutex_name)
        last_error = kernel32.GetLastError()
        if not self.mutex or last_error == ERROR_ALREADY_EXISTS:
            if self.mutex:
                try:
                    kernel32.CloseHandle(self.mutex)
                except Exception:
                    pass
                self.mutex = None
            self.is_acquired = False
            return False
        self.is_acquired = True
        return True

    def release(self):
        if self.mutex:
            try:
                ctypes.windll.kernel32.CloseHandle(self.mutex)
            except Exception:
                pass
            self.mutex = None
            self.is_acquired = False

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


# -------------------------------------------------------------
# 2.6 トラブル診断記録（Trouble Recorder: Skip Video Player同系統）
# -------------------------------------------------------------
class TroubleRecorder:
    MAX_EVENTS = 10000

    def __init__(self, diagnostics_dir=None, instance_id=None):
        self.diagnostics_dir = diagnostics_dir or os.path.join(DATA_DIR, "diagnostics")
        self.instance_id = instance_id or f"inst_{os.getpid()}_{int(time.time()*1000)}"
        self.is_recording = False
        self.start_perf_time = 0.0
        self.start_wall_time = None
        self.events = []
        self.dropped_count = 0
        self.lock = threading.RLock()
        self.start_snapshot = {}
        self.last_saved_path = None

    def start_recording(self, snapshot_dict=None):
        with self.lock:
            self.is_recording = True
            self.start_perf_time = time.perf_counter()
            self.start_wall_time = datetime.datetime.now()
            self.events = []
            self.dropped_count = 0
            self.start_snapshot = snapshot_dict or {}
        # Lock外で開始イベントを記録（同一Lock再取得・自己デッドロックを防止）
        self.record_event("recorder_started", pid=os.getpid(), instance=self.instance_id)

    def stop_recording(self, stop_snapshot_dict=None) -> str:
        with self.lock:
            if not self.is_recording:
                return self.last_saved_path or ""
            stop_wall_time = datetime.datetime.now()
            elapsed_sec = time.perf_counter() - self.start_perf_time

        # Lock外で停止イベントを記録
        self.record_event("recorder_stopped", elapsed=f"{elapsed_sec:.3f}s", recorded_count=len(self.events))

        with self.lock:
            self.is_recording = False
            events_copy = list(self.events)
            dropped_copy = self.dropped_count
            start_wall_copy = self.start_wall_time
            start_snap_copy = dict(self.start_snapshot)

        # ディスクI/OはLock外で安全に実行
        os.makedirs(self.diagnostics_dir, exist_ok=True)
        timestamp_str = stop_wall_time.strftime("%Y%m%d_%H%M%S")
        filename = f"screenshot_preset_trouble_{timestamp_str}.txt"
        file_path = os.path.join(self.diagnostics_dir, filename)

        content = self._generate_report_text(
            start_wall_copy, stop_wall_time, elapsed_sec,
            events_copy, dropped_copy, start_snap_copy,
            stop_snapshot_dict or {}
        )
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(content)

        with self.lock:
            self.last_saved_path = file_path
        return file_path

    def record_event(self, event_name: str, **kwargs):
        if not self.is_recording:
            return
        with self.lock:
            if not self.is_recording:
                return
            if len(self.events) >= self.MAX_EVENTS:
                self.dropped_count += 1
                return
            rel_ms = (time.perf_counter() - self.start_perf_time) * 1000.0
            kv_parts = []
            for k, v in kwargs.items():
                val_str = self._sanitize_value(k, v)
                kv_parts.append(f"{k}={val_str}")
            kv_text = " ".join(kv_parts)
            line = f"+ {rel_ms:8.1f}ms {event_name:<24} | {kv_text}"
            self.events.append(line)

    def _sanitize_value(self, key: str, value) -> str:
        if key in ("path", "folder", "preset_name", "filename", "filepath", "target_file"):
            return "<redacted>"
        s = str(value)
        if ":\\" in s or ":/" in s or "\\Users\\" in s:
            return "<path_redacted>"
        return s

    def _generate_report_text(self, start_wall_time, stop_wall_time, elapsed_sec, events, dropped_count, start_snapshot, stop_snapshot) -> str:
        lines = []
        lines.append("=" * 80)
        lines.append("SCREENSHOT PRESET TROUBLE REPORT")
        lines.append("=" * 80)
        rec_time_str = start_wall_time.strftime('%Y-%m-%d %H:%M:%S') if start_wall_time else "unknown"
        lines.append(f"Recorded At: {rec_time_str}")
        lines.append(f"PID: {os.getpid()}")
        lines.append(f"Instance ID: {self.instance_id}")
        lines.append("Single Instance Mutex: Local\\ScreenshotPreset_V01_SingleInstance (acquired=True)")
        lines.append("")
        lines.append("[START STATE SNAPSHOT]")
        for k, v in (start_snapshot or {}).items():
            lines.append(f"  {k}: {v}")
        lines.append("=" * 80)
        lines.append("[EVENT LOG]")
        lines.extend(events or [])
        lines.append("=" * 80)
        lines.append("[STOP STATE SNAPSHOT]")
        lines.append(f"Stopped At: {stop_wall_time.strftime('%Y-%m-%d %H:%M:%S')}")
        lines.append(f"Elapsed: {elapsed_sec:.3f}s")
        lines.append(f"Events Recorded: {len(events or [])}")
        lines.append(f"Dropped Events: {dropped_count}")
        for k, v in (stop_snapshot or {}).items():
            lines.append(f"  {k}: {v}")
        lines.append("=" * 80)
        return "\n".join(lines) + "\n"


# -------------------------------------------------------------
# 3. GDI+ による高品質JPEGキャプチャ（Windows標準機能のみ）
# -------------------------------------------------------------
class GdiplusCapture:
    def __init__(self):
        self.gdiplus = ctypes.windll.gdiplus
        self.user32 = ctypes.windll.user32
        self.gdi32 = ctypes.windll.gdi32
        self.token = ctypes.c_ulong()
        self._startup()

    def _startup(self):
        class GdiplusStartupInput(ctypes.Structure):
            _fields_ = [
                ("GdiplusVersion", wintypes.UINT),
                ("DebugEventCallback", ctypes.c_void_p),
                ("SuppressBackgroundThread", wintypes.BOOL),
                ("SuppressExternalCodecs", wintypes.BOOL),
            ]
        startup_in = GdiplusStartupInput(1, None, False, False)
        self.gdiplus.GdiplusStartup(ctypes.byref(self.token), ctypes.byref(startup_in), None)

    def shutdown(self):
        if self.token:
            self.gdiplus.GdiplusShutdown(self.token)
            self.token = None

    def capture_rect_to_jpeg(self, x, y, w, h, output_path, quality=95):
        w = max(1, int(w))
        h = max(1, int(h))
        x = int(x)
        y = int(y)

        hdc_screen = self.user32.GetDC(0)
        hdc_mem = self.gdi32.CreateCompatibleDC(hdc_screen)
        hbm = self.gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
        old_hbm = self.gdi32.SelectObject(hdc_mem, hbm)

        raster_op = 0x00CC0020 | 0x40000000
        self.gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, x, y, raster_op)

        self.gdi32.SelectObject(hdc_mem, old_hbm)
        self.gdi32.DeleteDC(hdc_mem)
        self.user32.ReleaseDC(0, hdc_screen)

        gp_bitmap = ctypes.c_void_p()
        status = self.gdiplus.GdipCreateBitmapFromHBITMAP(hbm, 0, ctypes.byref(gp_bitmap))
        if status != 0:
            self.gdi32.DeleteObject(hbm)
            raise RuntimeError(f"GdipCreateBitmapFromHBITMAP failed: status {status}")

        clsid_jpeg = (ctypes.c_ubyte * 16)(
            0x01, 0xF4, 0x7C, 0x55, 0x04, 0x1A, 0xD3, 0x11,
            0x9A, 0x73, 0x00, 0x00, 0xF8, 0x1E, 0xF3, 0x2E
        )
        guid_quality = (ctypes.c_ubyte * 16)(
            0xB5, 0xE4, 0x5B, 0x1D, 0x4A, 0xFA, 0x2D, 0x45,
            0x9C, 0xDD, 0x5D, 0xB3, 0x51, 0x05, 0xE7, 0xEB
        )

        class EncoderParameter(ctypes.Structure):
            _fields_ = [
                ("Guid", ctypes.c_ubyte * 16),
                ("NumberOfValues", wintypes.ULONG),
                ("Type", wintypes.ULONG),
                ("Value", ctypes.c_void_p),
            ]

        class EncoderParameters(ctypes.Structure):
            _fields_ = [
                ("Count", wintypes.UINT),
                ("Parameter", EncoderParameter * 1),
            ]

        quality_val = wintypes.ULONG(int(quality))
        param = EncoderParameter(
            guid_quality,
            1,
            4,
            ctypes.cast(ctypes.byref(quality_val), ctypes.c_void_p)
        )
        enc_params = EncoderParameters(1, (EncoderParameter * 1)(param))

        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)

        wchar_path = ctypes.c_wchar_p(output_path)
        save_status = self.gdiplus.GdipSaveImageToFile(
            gp_bitmap,
            wchar_path,
            ctypes.byref(clsid_jpeg),
            ctypes.byref(enc_params)
        )

        self.gdiplus.GdipDisposeImage(gp_bitmap)
        self.gdi32.DeleteObject(hbm)

        if save_status != 0:
            raise RuntimeError(f"GdipSaveImageToFile failed: status {save_status}")


# -------------------------------------------------------------
# 4. グローバルホットキー（Alt + S）監視
# -------------------------------------------------------------
class GlobalHotkey(threading.Thread):
    def __init__(self, on_hotkey, on_error=None, recorder=None):
        super().__init__(daemon=True)
        self.on_hotkey = on_hotkey
        self.on_error = on_error
        self.recorder = recorder
        self.thread_id = None
        self._stop_event = threading.Event()
        self.registered = False

    def run(self):
        self.thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        if self.recorder:
            self.recorder.record_event("hotkey_started", thread_id=self.thread_id)
        user32 = ctypes.windll.user32
        HOTKEY_ID = 101
        MOD_ALT = 0x0001
        VK_S = 0x53

        res = user32.RegisterHotKey(None, HOTKEY_ID, MOD_ALT, VK_S)
        if not res:
            self.registered = False
            if self.recorder:
                self.recorder.record_event("hotkey_failed", error="RegisterHotKey_failed")
            if self.on_error:
                self.on_error("Alt + S は他のソフトで使用中のため登録できませんでした。")
            return

        self.registered = True
        if self.recorder:
            self.recorder.record_event("hotkey_registered", hotkey_id=HOTKEY_ID, vk="VK_S", mod="MOD_ALT")
        msg = wintypes.MSG()
        while not self._stop_event.is_set():
            if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                if msg.message == 0x0312:
                    if msg.wParam == HOTKEY_ID:
                        if self.recorder:
                            self.recorder.record_event("hotkey_received", msg="WM_HOTKEY", hotkey_id=HOTKEY_ID)
                        self.on_hotkey()
                elif msg.message == 0x0012:
                    break
            time.sleep(0.04)

        user32.UnregisterHotKey(None, HOTKEY_ID)
        if self.recorder:
            self.recorder.record_event("hotkey_unregistered", hotkey_id=HOTKEY_ID)

    def stop(self):
        self._stop_event.set()
        if self.recorder:
            self.recorder.record_event("hotkey_stopping", thread_id=self.thread_id)
        if self.thread_id:
            ctypes.windll.user32.PostThreadMessageW(self.thread_id, 0x0012, 0, 0)
        if self.recorder:
            self.recorder.record_event("hotkey_stopped")


# -------------------------------------------------------------
# 5. グローバル右クリック監視（枠の表示/非表示トグル用）
# -------------------------------------------------------------
class GlobalRightClickHook(threading.Thread):
    def __init__(self, on_rclick, recorder=None, diagnostics=None, on_rclick_down=None):
        super().__init__(daemon=True)
        self.on_rclick = on_rclick
        self.on_rclick_down = on_rclick_down
        self.recorder = recorder
        self.diagnostics = diagnostics
        self.thread_id = None
        self._hook = None
        self._proc = None

    def run(self):
        if self.diagnostics:
            self.diagnostics.increment("hook_install_attempt_count")
            self.diagnostics.record("HOOK_INSTALL_ATTEMPT", reason_code="OK")
        self.thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        if self.recorder:
            self.recorder.record_event("hook_started", thread_id=self.thread_id)
        user32 = ctypes.windll.user32

        WH_MOUSE_LL = 14
        WM_RBUTTONDOWN = 0x0204
        WM_RBUTTONUP = 0x0205
        WM_NCRBUTTONDOWN = 0x00A4
        WM_NCRBUTTONUP = 0x00A5
        LRESULT = ctypes.c_ssize_t
        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [
                ("pt", wintypes.POINT),
                ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_ulong),
            ]

        def _hook_proc(nCode, wParam, lParam):
            if nCode >= 0 and wParam in (WM_RBUTTONDOWN, WM_RBUTTONUP, WM_NCRBUTTONDOWN, WM_NCRBUTTONUP):
                if self.diagnostics:
                    self.diagnostics.increment("hook_callback_count")
                    is_down = wParam in (WM_RBUTTONDOWN, WM_NCRBUTTONDOWN)
                    self.diagnostics.increment("raw_right_button_down_count" if is_down else "raw_right_button_up_count")
                    self.diagnostics.record("RIGHT_DOWN_RAW" if is_down else "RIGHT_UP_RAW", reason_code="OK")
                if wParam in (WM_RBUTTONDOWN, WM_NCRBUTTONDOWN):
                    if self.on_rclick_down:
                        try:
                            point = MSLLHOOKSTRUCT.from_address(lParam).pt if lParam else None
                            self.on_rclick_down(
                                int(point.x) if point else 0,
                                int(point.y) if point else 0,
                            )
                        except Exception:
                            pass
                    return user32.CallNextHookEx(self._hook, nCode, wParam, lParam)
                if self.recorder:
                    pt_str = ""
                    try:
                        if lParam:
                            hs = MSLLHOOKSTRUCT.from_address(lParam)
                            pt_str = f"({hs.pt.x},{hs.pt.y})"
                    except Exception:
                        pass
                    msg_name = "WM_RBUTTONUP" if wParam == WM_RBUTTONUP else "WM_NCRBUTTONUP"
                    self.recorder.record_event("hook_received", vk="VK_RBUTTON", msg=msg_name, pt=pt_str)
                try:
                    if self.diagnostics:
                        self.diagnostics.increment("toggle_candidate_count")
                        self.diagnostics.record("RIGHT_TOGGLE_CANDIDATE", reason_code="OK")
                    self.on_rclick()
                except Exception as e:
                    pass
            return user32.CallNextHookEx(self._hook, nCode, wParam, lParam)

        self._proc = HOOKPROC(_hook_proc)
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.CallNextHookEx.restype = LRESULT
        user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL

        self._hook = user32.SetWindowsHookExW(WH_MOUSE_LL, self._proc, None, 0)
        if not self._hook:
            if self.diagnostics:
                self.diagnostics.record("HOOK_INSTALL_RESULT", success=False, reason_code="HOOK_INSTALL_FAILED")
            if self.recorder:
                self.recorder.record_event("hook_failed", error="SetWindowsHookExW_failed")
            return

        if self.diagnostics:
            self.diagnostics.increment("hook_install_success_count")
            self.diagnostics.record("HOOK_INSTALL_RESULT", success=True, reason_code="OK")

        if self.recorder:
            self.recorder.record_event("hook_installed", hook_handle=self._hook)

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if self._hook:
            user32.UnhookWindowsHookEx(self._hook)
            self._hook = None
            if self.diagnostics:
                self.diagnostics.increment("hook_uninstall_count")
                self.diagnostics.record("HOOK_UNINSTALL", reason_code="OK")
            if self.recorder:
                self.recorder.record_event("hook_unhooked")

    def stop(self):
        if self.recorder:
            self.recorder.record_event("hook_stopping", thread_id=self.thread_id)
        if self.thread_id:
            ctypes.windll.user32.PostThreadMessageW(self.thread_id, 0x0012, 0, 0)
        if self.recorder:
            self.recorder.record_event("hook_stopped")


# -------------------------------------------------------------
# 5.5 通知領域アイコンは使用しない
# -------------------------------------------------------------
# Screenshot Presetの常駐中アンカーは通常のTkトップレベルとWindowsタスクバー。
# Shell_NotifyIconによる通知領域アイコン、独自メニュー、バックグラウンド
# トレイホストは作成しない。
# -------------------------------------------------------------
# 6. Windowsウィンドウ自動選択（既存Capture Frameへgeometryだけ渡す）
# -------------------------------------------------------------
class WindowTargetResolver:
    """カーソル下のtop-level HWNDを安全な外形情報へ解決する。

    共有診断へHWND、タイトル、プロセス情報は渡さず、内部処理だけで使用する。
    """
    DWMWA_EXTENDED_FRAME_BOUNDS = 9
    DWMWA_CLOAKED = 14
    GA_ROOT = 2
    GW_OWNER = 4
    INVALID_CLASSES = {
        "PROGMAN", "WORKERW", "SHELL_TRAYWND", "SHELL_SECONDARYTRAYWND",
        "TRAYNOTIFYWND", "NOTIFYICONOVERFLOWWINDOW", "#32768",
    }

    def __init__(self, user32=None, dwmapi=None):
        self.user32 = user32 or ctypes.windll.user32
        self.dwmapi = dwmapi or getattr(ctypes.windll, "dwmapi", None)
        # 実WindowsではHWNDが64bitになるため、既存resolverのnative APIだけ
        # 明示的に型付けする。合成テスト用のfake APIでは設定できる場合だけ行う。
        for name, argtypes, restype in (
            ("WindowFromPoint", [wintypes.POINT], wintypes.HWND),
            ("GetAncestor", [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            ("GetClassNameW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            ("IsWindowVisible", [wintypes.HWND], wintypes.BOOL),
            ("IsIconic", [wintypes.HWND], wintypes.BOOL),
            ("GetWindowRect", [wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
        ):
            try:
                function = getattr(self.user32, name)
                function.argtypes = argtypes
                function.restype = restype
            except Exception:
                pass
        if self.dwmapi is not None:
            try:
                self.dwmapi.DwmGetWindowAttribute.argtypes = [
                    wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                ]
                self.dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
            except Exception:
                pass

    @staticmethod
    def _rect_dict(rect, source):
        x = int(rect.left)
        y = int(rect.top)
        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
        if width <= 0 or height <= 0:
            return None
        return {"x": x, "y": y, "width": width, "height": height, "source": source}

    def _class_name(self, hwnd):
        try:
            buffer = ctypes.create_unicode_buffer(256)
            length = self.user32.GetClassNameW(hwnd, buffer, len(buffer))
            return buffer.value[:int(length)].upper()
        except Exception:
            return ""

    def _is_cloaked(self, hwnd):
        if self.dwmapi is None:
            return False
        try:
            cloaked = wintypes.DWORD(0)
            result = self.dwmapi.DwmGetWindowAttribute(
                hwnd, self.DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
            )
            return result == 0 and bool(cloaked.value)
        except Exception:
            return False

    def _bounds(self, hwnd):
        if self.dwmapi is not None:
            try:
                rect = wintypes.RECT()
                result = self.dwmapi.DwmGetWindowAttribute(
                    hwnd, self.DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)
                )
                if result == 0:
                    value = self._rect_dict(rect, "DWM_EXTENDED_FRAME_BOUNDS")
                    if value:
                        return value
            except Exception:
                pass
        try:
            rect = wintypes.RECT()
            if self.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return self._rect_dict(rect, "GET_WINDOW_RECT")
        except Exception:
            pass
        return None

    def resolve_at_point(self, x, y, excluded_hwnds=None):
        excluded = {int(value) for value in (excluded_hwnds or set()) if value}
        try:
            point = wintypes.POINT(int(x), int(y))
            hwnd = int(self.user32.WindowFromPoint(point) or 0)
        except Exception:
            return {"valid": False, "reason": "WINDOW_FROM_POINT_FAILED"}
        if not hwnd or hwnd in excluded:
            return {"valid": False, "reason": "OWN_OR_EMPTY_TARGET"}
        try:
            root_hwnd = int(self.user32.GetAncestor(hwnd, self.GA_ROOT) or hwnd)
        except Exception:
            root_hwnd = hwnd
        if root_hwnd in excluded:
            return {"valid": False, "reason": "OWN_TARGET"}
        try:
            if hasattr(self.user32, "IsWindowVisible") and not self.user32.IsWindowVisible(root_hwnd):
                return {"valid": False, "reason": "INVISIBLE_TARGET"}
            if hasattr(self.user32, "IsIconic") and self.user32.IsIconic(root_hwnd):
                return {"valid": False, "reason": "MINIMIZED_TARGET"}
        except Exception:
            return {"valid": False, "reason": "WINDOW_STATE_FAILED"}
        if self._is_cloaked(root_hwnd):
            return {"valid": False, "reason": "CLOAKED_TARGET"}
        if self._class_name(root_hwnd) in self.INVALID_CLASSES:
            return {"valid": False, "reason": "DESKTOP_SHELL_TARGET"}
        bounds = self._bounds(root_hwnd)
        if not bounds:
            return {"valid": False, "reason": "INVALID_BOUNDS"}
        try:
            owner = int(self.user32.GetWindow(root_hwnd, self.GW_OWNER) or 0)
        except Exception:
            owner = 0
        bounds.update({
            "valid": True,
            "hwnd": root_hwnd,
            "classification": "DIALOG" if owner else "TOP_LEVEL",
        })
        return bounds


class MonitorAreaResolver:
    """右クリック地点を含むモニターのrcMonitor/rcWorkを解決する。"""

    MONITOR_DEFAULTTONEAREST = 2

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    def __init__(self, user32=None):
        self.user32 = user32 or ctypes.windll.user32
        for name, argtypes, restype in (
            ("MonitorFromPoint", [wintypes.POINT, wintypes.DWORD], wintypes.HMONITOR),
            ("GetMonitorInfoW", [wintypes.HMONITOR, ctypes.POINTER(self.MONITORINFO)], wintypes.BOOL),
        ):
            try:
                function = getattr(self.user32, name)
                function.argtypes = argtypes
                function.restype = restype
            except Exception:
                pass

    @staticmethod
    def _rect_dict(rect, source):
        x = int(rect.left)
        y = int(rect.top)
        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
        if width <= 0 or height <= 0:
            return None
        return {
            "valid": True,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "source": source,
        }

    def resolve_at_point(self, x, y, use_work_area):
        try:
            point = wintypes.POINT(int(x), int(y))
            monitor = self.user32.MonitorFromPoint(
                point, self.MONITOR_DEFAULTTONEAREST
            )
            if not monitor:
                return {"valid": False, "reason": "MONITOR_FROM_POINT_FAILED"}
            info = self.MONITORINFO()
            info.cbSize = ctypes.sizeof(self.MONITORINFO)
            if not self.user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                return {"valid": False, "reason": "MONITOR_INFO_FAILED"}
            rect = info.rcWork if use_work_area else info.rcMonitor
            source = "MONITOR_RC_WORK" if use_work_area else "MONITOR_RC_MONITOR"
            result = self._rect_dict(rect, source)
            return result or {"valid": False, "reason": "MONITOR_INVALID_BOUNDS"}
        except Exception:
            return {"valid": False, "reason": "MONITOR_RESOLVE_FAILED"}


class ShellSurfaceResolver:
    """デスクトップ／タスクバー／通知領域を安全に分類する。

    文字列はWindowsの固定クラス名だけを扱い、タイトルやHWNDを診断へ渡さない。
    """

    GA_ROOT = 2
    DESKTOP_ROOT_CLASSES = {"PROGMAN", "WORKERW"}
    DESKTOP_CHILD_CLASSES = {"SHELLDLL_DEFVIEW", "SYSLISTVIEW32"}
    TASKBAR_ROOT_CLASSES = {"SHELL_TRAYWND", "SHELL_SECONDARYTRAYWND"}
    TASKBAR_CHILD_CLASSES = {"TRAYNOTIFYWND", "NOTIFYICONOVERFLOWWINDOW"}

    def __init__(self, user32=None):
        self.user32 = user32 or ctypes.windll.user32
        for name, argtypes, restype in (
            ("WindowFromPoint", [wintypes.POINT], wintypes.HWND),
            ("GetAncestor", [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            ("GetParent", [wintypes.HWND], wintypes.HWND),
            ("GetClassNameW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
        ):
            try:
                function = getattr(self.user32, name)
                function.argtypes = argtypes
                function.restype = restype
            except Exception:
                pass

    def _class_name(self, hwnd):
        try:
            buffer = ctypes.create_unicode_buffer(256)
            length = self.user32.GetClassNameW(hwnd, buffer, len(buffer))
            return buffer.value[:int(length)].upper()
        except Exception:
            return ""

    def _class_chain(self, hwnd):
        chain = []
        seen = set()
        current = int(hwnd or 0)
        for _ in range(16):
            if not current or current in seen:
                break
            seen.add(current)
            chain.append(self._class_name(current))
            try:
                parent = int(self.user32.GetParent(current) or 0)
            except Exception:
                parent = 0
            if not parent:
                break
            current = parent
        try:
            root = int(self.user32.GetAncestor(hwnd, self.GA_ROOT) or 0)
        except Exception:
            root = 0
        if root and root not in seen:
            chain.append(self._class_name(root))
        return [item for item in chain if item]

    def classify(self, x, y):
        try:
            hwnd = int(self.user32.WindowFromPoint(wintypes.POINT(int(x), int(y))) or 0)
        except Exception:
            return "UNKNOWN"
        if not hwnd:
            return "UNKNOWN"
        classes = self._class_chain(hwnd)
        class_set = set(classes)
        if class_set & self.TASKBAR_CHILD_CLASSES:
            # 通知領域はタスクバーと同じくfull monitorへ吸着するため別分類にする。
            return "NOTIFICATION_AREA"
        if class_set & self.TASKBAR_ROOT_CLASSES:
            return "TASKBAR"
        if class_set & self.DESKTOP_ROOT_CLASSES:
            # デスクトップ背景はProgman/WorkerW自身、または既知の
            # SHELLDLL_DefView/SysListView32子孫に限定する。WorkerW配下の
            # 任意アプリをデスクトップと誤認しない。
            if classes and classes[0] in self.DESKTOP_ROOT_CLASSES:
                return "DESKTOP"
            if class_set & self.DESKTOP_CHILD_CLASSES:
                return "DESKTOP"
        return "OTHER"


class WindowPickerHighlight(tk.Toplevel):
    """非アクティブ化した最小枠。対象解決時には必ず一時非表示にする。"""
    def __init__(self, master):
        super().__init__(master)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.transparent_color = "#000001"
        self.config(bg=self.transparent_color)
        try:
            self.attributes("-transparentcolor", self.transparent_color)
        except Exception:
            pass
        self.canvas = tk.Canvas(self, bg=self.transparent_color, highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self._set_click_through_no_activate()
        self.withdraw()

    def _set_click_through_no_activate(self):
        try:
            hwnd = int(self.winfo_id())
            user32 = ctypes.windll.user32
            get_long = getattr(user32, "GetWindowLongPtrW", None) or getattr(user32, "GetWindowLongW")
            set_long = getattr(user32, "SetWindowLongPtrW", None) or getattr(user32, "SetWindowLongW")
            index = -20  # GWL_EXSTYLE
            style = int(get_long(hwnd, index))
            style |= 0x00000020 | 0x00000080 | 0x00080000 | 0x08000000
            set_long(hwnd, index, style)
        except Exception:
            pass

    @staticmethod
    def _geometry(x, y, width, height):
        sx = "+" if x >= 0 else "+-"
        sy = "+" if y >= 0 else "+-"
        return f"{max(1, int(width))}x{max(1, int(height))}{sx}{abs(int(x))}{sy}{abs(int(y))}"

    def set_bounds(self, x, y, width, height):
        self.geometry(self._geometry(x, y, width, height))
        self.canvas.delete("all")
        self.canvas.create_rectangle(2, 2, max(2, int(width) - 2), max(2, int(height) - 2), outline="#00BFFF", width=3)
        try:
            self.deiconify()
            self.lift()
            self.attributes("-topmost", True)
        except Exception:
            pass


class WindowPickerHook(threading.Thread):
    """Picker中だけ使う低レベル入力監視。対象アプリへクリックを渡さない。"""
    def __init__(self, callback):
        super().__init__(daemon=True)
        self.callback = callback
        self.thread_id = None
        self._mouse_hook = None
        self._keyboard_hook = None
        self._mouse_proc = None
        self._keyboard_proc = None
        self.ready_event = threading.Event()
        self.ready = False

    def run(self):
        user32 = ctypes.windll.user32
        self.thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        LRESULT = ctypes.c_ssize_t
        WH_MOUSE_LL, WH_KEYBOARD_LL = 14, 13
        WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0200, 0x0201, 0x0202
        WM_RBUTTONDOWN, WM_RBUTTONUP, WM_KEYDOWN = 0x0204, 0x0205, 0x0100
        VK_ESCAPE = 0x1B

        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_ulong)]

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_ulong)]

        MOUSEPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        KEYBOARDPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        def mouse_proc(n_code, w_param, l_param):
            if n_code >= 0:
                try:
                    event = MSLLHOOKSTRUCT.from_address(l_param).pt
                    if w_param == WM_MOUSEMOVE:
                        self.callback("move", int(event.x), int(event.y))
                        return user32.CallNextHookEx(self._mouse_hook, n_code, w_param, l_param)
                    if w_param in (WM_LBUTTONDOWN, WM_RBUTTONDOWN):
                        self.callback("left_click" if w_param == WM_LBUTTONDOWN else "right_click", int(event.x), int(event.y))
                        return 1
                    if w_param in (WM_LBUTTONUP, WM_RBUTTONUP):
                        return 1
                except Exception:
                    pass
            return user32.CallNextHookEx(self._mouse_hook, n_code, w_param, l_param)

        def keyboard_proc(n_code, w_param, l_param):
            if n_code >= 0 and w_param == WM_KEYDOWN:
                try:
                    key = KBDLLHOOKSTRUCT.from_address(l_param).vkCode
                    if key == VK_ESCAPE:
                        self.callback("escape", 0, 0)
                        return 1
                except Exception:
                    pass
            return user32.CallNextHookEx(self._keyboard_hook, n_code, w_param, l_param)

        self._mouse_proc = MOUSEPROC(mouse_proc)
        self._keyboard_proc = KEYBOARDPROC(keyboard_proc)
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        try:
            self._mouse_hook = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc, None, 0)
            self._keyboard_hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._keyboard_proc, None, 0)
        except Exception:
            self._mouse_hook = None
            self._keyboard_hook = None
        self.ready = bool(self._mouse_hook and self._keyboard_hook)
        self.ready_event.set()
        if not self._mouse_hook or not self._keyboard_hook:
            if self._mouse_hook:
                user32.UnhookWindowsHookEx(self._mouse_hook)
            if self._keyboard_hook:
                user32.UnhookWindowsHookEx(self._keyboard_hook)
            return
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        if self._mouse_hook:
            user32.UnhookWindowsHookEx(self._mouse_hook)
            self._mouse_hook = None
        if self._keyboard_hook:
            user32.UnhookWindowsHookEx(self._keyboard_hook)
            self._keyboard_hook = None

    def stop(self):
        if self.thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(self.thread_id, 0x0012, 0, 0)
            except Exception:
                pass


# -------------------------------------------------------------
# 7. 改良版 緑色の撮影枠ウィンドウ
# -------------------------------------------------------------
class CaptureFrameWindow(tk.Toplevel):
    _instance_count = 0
    _create_count = 0
    RESIZE_HIT_PX = 8
    MOVE_BAND_PX = 18
    CORNER_HIT_PX = 22
    MIN_WIDTH = 100
    MIN_HEIGHT = 80

    def __init__(self, master, on_update_callback=None, on_capture_click=None, on_close_click=None, recorder=None, diagnostics=None):
        super().__init__(master)
        self.on_update_callback = on_update_callback
        self.on_capture_click = on_capture_click
        self.on_close_click = on_close_click
        self.recorder = recorder
        self.diagnostics = diagnostics
        type(self)._instance_count += 1
        type(self)._create_count += 1
        self.diagnostic_frame_id = f"FRAME{type(self)._create_count}"
        self._diagnostic_destroyed = False
        if self.diagnostics:
            self.diagnostics.increment("frame_create_count")
            self.diagnostics.record(
                "FRAME_CREATE", frame_id=self.diagnostic_frame_id,
                instance_count=type(self)._instance_count, reason_code="OK",
            )

        self.title("撮影枠")
        self.overrideredirect(True)
        self.attributes("-topmost", True)

        self.default_color = "#00FF00"
        self.normal_color = self.default_color
        self.flash_color = "#FFFFFF"
        self.border_color = self.normal_color
        self.transparent_color = "#000001"
        self.config(bg=self.transparent_color)
        self.attributes("-transparentcolor", self.transparent_color)

        self.curr_x = 100
        self.curr_y = 100
        self.curr_w = 640
        self.curr_h = 480
        self.resize_hit_px = self.RESIZE_HIT_PX
        self.move_band_px = self.MOVE_BAND_PX
        self.corner_hit_px = self.CORNER_HIT_PX
        self.frame_thickness = self.resize_hit_px + self.move_band_px
        self.handle_size = self.corner_hit_px
        self.countdown_text = None
        self.opacity = 100

        self.canvas = tk.Canvas(self, bg=self.transparent_color, highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)

        self.drag_mode = None
        self.start_mouse_x = 0
        self.start_mouse_y = 0
        self.start_win_x = 0
        self.start_win_y = 0
        self.start_win_w = 0
        self.start_win_h = 0

        self.canvas.bind("<ButtonPress-1>", self._on_mouse_down)
        self.canvas.bind("<B1-Motion>", self._on_mouse_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_mouse_up)
        self.canvas.bind("<Motion>", self._on_mouse_hover)

        self._apply_geometry()
        self._redraw_frame()

    def destroy(self):
        if not self._diagnostic_destroyed:
            self._diagnostic_destroyed = True
            type(self)._instance_count = max(0, type(self)._instance_count - 1)
            if self.diagnostics:
                self.diagnostics.increment("frame_destroy_count")
                self.diagnostics.record(
                    "FRAME_DESTROY", frame_id=self.diagnostic_frame_id,
                    instance_count=type(self)._instance_count, reason_code="OK",
                )
        super().destroy()

    def set_bounds(self, x, y, w, h):
        self.curr_x = int(x)
        self.curr_y = int(y)
        self.curr_w = max(int(w), self.MIN_WIDTH)
        self.curr_h = max(int(h), self.MIN_HEIGHT)
        self._apply_geometry()
        self._redraw_frame()
        self._notify_update()
        if self.recorder:
            self.recorder.record_event("frame_bounds_changed", bounds=f"{self.curr_x},{self.curr_y},{self.curr_w}x{self.curr_h}")

    def set_color(self, color):
        """撮影枠の表示色を設定"""
        if not color:
            color = self.default_color
        self.normal_color = color
        self.border_color = color
        self._redraw_frame()
        self.update_idletasks()

    def set_opacity(self, opacity):
        """撮影枠の透明度を設定（15%〜100%）"""
        try:
            val = int(opacity)
            val = max(15, min(100, val))
            self.opacity = val
            alpha_float = val / 100.0
            self.attributes("-alpha", alpha_float)
        except Exception as e:
            print(f"透明度設定エラー: {e}")

    def get_capture_rect(self):
        return self.curr_x, self.curr_y, self.curr_w, self.curr_h

    def set_countdown(self, text):
        self.countdown_text = text
        self._redraw_frame()

    def flash_shutter(self):
        self.border_color = self.flash_color
        self._redraw_frame()
        self.update_idletasks()

    def restore_border_color(self):
        self.border_color = self.normal_color
        self.countdown_text = None
        self._redraw_frame()
        self.update_idletasks()

    def _apply_geometry(self):
        # Tkinterのジオメトリ文字列で、負の座標を右端/下端基準オフセットと解釈させないため、
        # 常に '+' を明示する（例: 1200x800+-500+100）
        sign_x = "+" if self.curr_x >= 0 else "+-"
        val_x = abs(self.curr_x) if self.curr_x < 0 else self.curr_x
        sign_y = "+" if self.curr_y >= 0 else "+-"
        val_y = abs(self.curr_y) if self.curr_y < 0 else self.curr_y
        geom = f"{self.curr_w}x{self.curr_h}{sign_x}{val_x}{sign_y}{val_y}"
        self.geometry(geom)

    @staticmethod
    def _lighten_color(color, amount=0.45):
        """枠色を白へ混色し、半透明風の同系色Move Bandを作る。"""
        try:
            value = str(color).lstrip("#")
            if len(value) != 6:
                raise ValueError
            channels = [int(value[index:index + 2], 16) for index in (0, 2, 4)]
            mixed = [round(channel + (255 - channel) * amount) for channel in channels]
            return "#" + "".join(f"{channel:02X}" for channel in mixed)
        except (TypeError, ValueError):
            return color

    def _redraw_frame(self):
        self.canvas.delete("all")
        w = self.curr_w
        h = self.curr_h
        r = self.resize_hit_px
        m = self.move_band_px
        t = r + m
        move_color = self._lighten_color(self.border_color)

        # 1. 外周のResize Edge
        self.canvas.create_rectangle(0, 0, w, r, fill=self.border_color, outline=self.border_color, tags="resize_top")
        self.canvas.create_rectangle(0, h - r, w, h, fill=self.border_color, outline=self.border_color, tags="resize_bottom")
        self.canvas.create_rectangle(0, r, r, h - r, fill=self.border_color, outline=self.border_color, tags="resize_left")
        self.canvas.create_rectangle(w - r, r, w, h - r, fill=self.border_color, outline=self.border_color, tags="resize_right")

        # 2. Resize Edge直内側を一周するMove Band
        self.canvas.create_rectangle(r, r, w - r, r + m, fill=move_color, outline=move_color, tags="move_band_top")
        self.canvas.create_rectangle(r, h - r - m, w - r, h - r, fill=move_color, outline=move_color, tags="move_band_bottom")
        self.canvas.create_rectangle(r, r + m, r + m, h - r - m, fill=move_color, outline=move_color, tags="move_band_left")
        self.canvas.create_rectangle(w - r - m, r + m, w - r, h - r - m, fill=move_color, outline=move_color, tags="move_band_right")

        bar_text = self.countdown_text if self.countdown_text else f"{w}x{h}"
        self.canvas.create_text(w // 2, r + m // 2, text=bar_text, fill="#000000", font=("Meiryo UI", 8, "bold"), tags="move_band_top")

        # 3. 四隅のリサイズハンドル印（四隅の強調ライン）
        corner_hl = "#000000"
        self.canvas.create_rectangle(0, 0, self.corner_hit_px, 2, fill=corner_hl, outline="", tags="handle_nw")
        self.canvas.create_rectangle(0, 0, 2, self.corner_hit_px, fill=corner_hl, outline="", tags="handle_nw")

        self.canvas.create_rectangle(w - self.corner_hit_px, 0, w, 2, fill=corner_hl, outline="", tags="handle_ne")
        self.canvas.create_rectangle(w - 2, 0, w, self.corner_hit_px, fill=corner_hl, outline="", tags="handle_ne")

        self.canvas.create_rectangle(0, h - 2, self.corner_hit_px, h, fill=corner_hl, outline="", tags="handle_sw")
        self.canvas.create_rectangle(0, h - self.corner_hit_px, 2, h, fill=corner_hl, outline="", tags="handle_sw")

        self.canvas.create_rectangle(w - self.corner_hit_px, h - 2, w, h, fill=corner_hl, outline="", tags="handle_se")
        self.canvas.create_rectangle(w - 2, h - self.corner_hit_px, w, h, fill=corner_hl, outline="", tags="handle_se")

        # 4. 枠上の「×」ボタン（右上）
        close_x2 = w - t - 4
        close_x1 = close_x2 - 20
        close_y1 = 2
        close_y2 = t - 2
        self.canvas.create_rectangle(close_x1, close_y1, close_x2, close_y2, fill=self.border_color, outline=corner_hl, width=1, tags="btn_close")
        self.canvas.create_text((close_x1 + close_x2) // 2, (close_y1 + close_y2) // 2, text="×", fill="#000000", font=("Meiryo UI", 9, "bold"), tags="btn_close")

        # 5. 枠上の「📸」シャッターボタン（右下）
        cam_x2 = w - t - 4
        cam_x1 = cam_x2 - 26
        cam_y2 = h - 2
        cam_y1 = h - t + 2
        self.canvas.create_rectangle(cam_x1, cam_y1, cam_x2, cam_y2, fill=self.border_color, outline=corner_hl, width=1, tags="btn_capture")
        self.canvas.create_text((cam_x1 + cam_x2) // 2, (cam_y1 + cam_y2) // 2, text="📸", font=("Meiryo UI", 8), tags="btn_capture")

    def _get_hit_target(self, x, y):
        w, h = self.curr_w, self.curr_h
        r = self.resize_hit_px
        m = self.move_band_px
        corner = self.corner_hit_px
        t = r + m

        # 1. 右上の閉じるボタン
        close_x2 = w - t - 4
        close_x1 = close_x2 - 20
        if close_x1 <= x <= close_x2 and 2 <= y <= (t - 2):
            return "btn_close"

        # 2. 右下のシャッターボタン
        cam_x2 = w - t - 4
        cam_x1 = cam_x2 - 26
        if cam_x1 <= x <= cam_x2 and (h - t + 2) <= y <= (h - 2):
            return "btn_capture"

        # 3. Corner Resize（EdgeとMove Bandより優先）
        if x <= corner and y <= corner: return "nw"
        if x >= w - corner and y <= corner: return "ne"
        if x <= corner and y >= h - corner: return "sw"
        if x >= w - corner and y >= h - corner: return "se"

        # 4. 外周Edge Resize（Move Bandより優先）
        if y <= r: return "n"
        if y >= h - r: return "s"
        if x <= r: return "w"
        if x >= w - r: return "e"

        # 5. 外周直内側のMove Band
        if r < y <= t or h - t <= y < h - r: return "move"
        if r < x <= t or w - t <= x < w - r: return "move"

        # 6. 中央の透明Capture Areaは操作対象外
        return None

    def _on_mouse_hover(self, event):
        target = self._get_hit_target(event.x, event.y)
        if target in ("btn_close", "btn_capture"):
            self.config(cursor="hand2")
        elif target in ("nw", "se"):
            self.config(cursor="size_nw_se")
        elif target in ("ne", "sw"):
            self.config(cursor="size_ne_sw")
        elif target in ("n", "s"):
            self.config(cursor="size_ns")
        elif target in ("w", "e"):
            self.config(cursor="size_we")
        elif target == "move":
            self.config(cursor="fleur")
        else:
            self.config(cursor="")

    def _on_mouse_down(self, event):
        target = self._get_hit_target(event.x, event.y)
        if not target: return

        if target == "btn_close":
            if self.on_close_click:
                self.on_close_click()
            return

        if target == "btn_capture":
            if self.on_capture_click:
                self.on_capture_click()
            return

        self.drag_mode = target
        if self.recorder:
            self.recorder.record_event(
                "frame_drag_begin",
                mode=target,
                pt=f"({event.x_root},{event.y_root})",
                bounds=f"{self.curr_x},{self.curr_y},{self.curr_w}x{self.curr_h}"
            )
        self.start_mouse_x = self.winfo_pointerx()
        self.start_mouse_y = self.winfo_pointery()
        self.start_win_x = self.curr_x
        self.start_win_y = self.curr_y
        self.start_win_w = self.curr_w
        self.start_win_h = self.curr_h

    def _on_mouse_drag(self, event):
        if not self.drag_mode: return

        cur_x = self.winfo_pointerx()
        cur_y = self.winfo_pointery()
        dx = cur_x - self.start_mouse_x
        dy = cur_y - self.start_mouse_y
        min_w, min_h = self.MIN_WIDTH, self.MIN_HEIGHT

        if self.drag_mode == "move":
            # 【最重要仕様】ドラッグ移動時は X, Y 座標のみを変更。width, height は絶対に変更しない（1pxも変更しない）
            self.curr_x = self.start_win_x + dx
            self.curr_y = self.start_win_y + dy
            self.curr_w = self.start_win_w
            self.curr_h = self.start_win_h
        elif self.drag_mode == "se":
            self.curr_w = max(min_w, self.start_win_w + dx)
            self.curr_h = max(min_h, self.start_win_h + dy)
        elif self.drag_mode == "sw":
            new_w = max(min_w, self.start_win_w - dx)
            self.curr_x = self.start_win_x + (self.start_win_w - new_w)
            self.curr_w = new_w
            self.curr_h = max(min_h, self.start_win_h + dy)
        elif self.drag_mode == "ne":
            self.curr_w = max(min_w, self.start_win_w + dx)
            new_h = max(min_h, self.start_win_h - dy)
            self.curr_y = self.start_win_y + (self.start_win_h - new_h)
            self.curr_h = new_h
        elif self.drag_mode == "nw":
            new_w = max(min_w, self.start_win_w - dx)
            new_h = max(min_h, self.start_win_h - dy)
            self.curr_x = self.start_win_x + (self.start_win_w - new_w)
            self.curr_y = self.start_win_y + (self.start_win_h - new_h)
            self.curr_w = new_w
            self.curr_h = new_h
        elif self.drag_mode == "e":
            self.curr_w = max(min_w, self.start_win_w + dx)
        elif self.drag_mode == "s":
            self.curr_h = max(min_h, self.start_win_h + dy)
        elif self.drag_mode == "w":
            new_w = max(min_w, self.start_win_w - dx)
            self.curr_x = self.start_win_x + (self.start_win_w - new_w)
            self.curr_w = new_w
        elif self.drag_mode == "n":
            new_h = max(min_h, self.start_win_h - dy)
            self.curr_y = self.start_win_y + (self.start_win_h - new_h)
            self.curr_h = new_h

        self._apply_geometry()
        self._redraw_frame()
        self._notify_update()

    def _on_mouse_up(self, event):
        if self.recorder and self.drag_mode:
            self.recorder.record_event(
                "frame_drag_end",
                mode=self.drag_mode,
                bounds=f"{self.curr_x},{self.curr_y},{self.curr_w}x{self.curr_h}"
            )
        self.drag_mode = None
        self._notify_update()

    def _notify_update(self):
        if self.on_update_callback:
            self.on_update_callback(self.curr_x, self.curr_y, self.curr_w, self.curr_h)


# -------------------------------------------------------------
# 6. メイン操作パネル（コントロールウィンドウ）
# -------------------------------------------------------------
class MainControlApp:
    _instance_count = 0
    diagnostics = _NULL_DIAGNOSTICS
    trouble_recorder = None
    auto_hide_generation = 0

    def __init__(self, root, instance_guard=None):
        type(self)._instance_count += 1
        self.root = root
        self.instance_guard = instance_guard
        self.trouble_recorder = TroubleRecorder()
        self.diagnostics = PrivacySafeDiagnostics(tk.TkVersion, tk.TclVersion)
        self._diagnostic_preview_snapshot = None
        self.root.title("AmaRecCo風 スクリーンショットツール (Ver 0.1)")
        self.root.geometry("720x630")
        self.root.minsize(680, 560)

        self.capturer = GdiplusCapture()
        self.presets = []
        self.selected_preset_id = None
        self.selected_preset_ids = set()
        self.displayed_presets = []
        self.selection_anchor_index = None
        self.preset_undo_stack = []
        self.preset_redo_stack = []
        self.preset_history_entries = []
        self.jpeg_quality = 95
        self.frame_visible = True
        self.capture_affinity_status = {}

        # 撮影枠の現在色（デフォルトは緑 #00FF00）
        self.current_frame_color = "#00FF00"
        self.frame_color_var = tk.StringVar(value=self.current_frame_color)

        # 撮影枠の透明度（15%〜100%、デフォルト100%）
        self.frame_opacity_var = tk.IntVar(value=100)

        # 共通保存先フォルダ（全プリセット共通）
        self.common_save_folder = DEFAULT_CAPTURE_DIR
        self.show_in_explorer_var = tk.BooleanVar(value=False)

        # 遅延撮影（カウントダウン: 0=なし, 3, 5, 10）
        self.delay_seconds_var = tk.IntVar(value=0)
        self.countdown_remaining = 0
        self.is_counting_down = False
        self.countdown_after_id = None
        self.countdown_generation = 0
        self.countdown_committed_generation = None
        self.is_capturing = False
        self.last_capture_time = 0.0
        # 撮影はGUIスレッド上で直列実行する。撮影中に届いた要求だけを
        # 小さな上限付きキューへ保持し、無制限にメモリを増やさない。
        self.pending_capture_requests = deque()
        self.pending_capture_queue_limit = CAPTURE_PENDING_LIMIT
        self._pending_capture_drain_active = False
        self._capture_shutdown = False
        self._active_capture_trigger = None

        # 自動非表示タイマー管理（右クリックまたは枠操作時にタイマー基準時間をリセット）
        self.auto_hide_enabled_var = tk.BooleanVar(value=False)
        self.auto_hide_seconds_var = tk.IntVar(value=5)
        self.auto_hide_is_counting = False
        self.last_activity_time = time.time()
        self.last_rclick_time = 0.0
        self.auto_hide_loop_id = None
        self.auto_hide_generation = 0

        # ウィンドウ自動選択（picker）は通常撮影とは独立した一時モード。
        # 選択中の候補はgeometryだけを扱い、プリセットは変更しない。
        self.window_picker_active = False
        self.window_picker_hook = None
        self.window_picker_highlight = None
        self.window_picker_resolver = WindowTargetResolver()
        self.monitor_area_resolver = MonitorAreaResolver()
        # Screenshot Preset自身は通知領域アイコンを所有しない。Shellの
        # 通知領域／タスクバー分類だけを使い、自己トレイ矩形は扱わない。
        self.shell_surface_resolver = ShellSurfaceResolver()
        self.window_picker_prior_state = None
        self.window_picker_candidate = None
        self.window_picker_last_invalid_reason = None
        self.window_picker_just_cancelled_until = 0.0

        # 常駐中の状態と、同一プロセス内だけ有効なウィンドウ吸着モード。
        # 起動時は必ずON。前回セッションやapp_stateの値には依存しない。
        self.snap_mode_enabled = True
        self.tray_icon = None
        self._right_click_down_last_time = 0.0
        self._right_click_suppress_up_until = 0.0

        # 撮影枠ウィンドウ
        self.capture_frame = CaptureFrameWindow(
            self.root,
            on_update_callback=self.on_frame_updated,
            on_capture_click=lambda: self.start_capture_flow(
                force_if_countdown=True, trigger="FRAME_BUTTON"
            ),
            on_close_click=self.on_frame_close_button_clicked,
            recorder=self.trouble_recorder,
            diagnostics=self.diagnostics
        )

        self._build_ui()
        self.root.bind_all("<ButtonPress>", self._on_user_activity, add="+")
        self.root.bind_all("<ButtonRelease>", self._on_user_activity, add="+")
        self.root.bind_all("<B1-Motion>", self._on_user_activity, add="+")
        self.root.bind_all("<KeyPress>", self._on_user_activity, add="+")
        self._load_presets()
        self._reload_preset_history()
        self._load_app_state()
        self._fit_control_window_to_content()
        self._refresh_capture_exclusion()

        # 自動非表示の定期監視ループ開始 (200msごと)
        self._schedule_auto_hide_loop()

        # ホットキー (Alt + S) および 右クリック監視
        def _post_to_gui(fn, event_name=None):
            if self.trouble_recorder and event_name:
                self.trouble_recorder.record_event("gui_posted", event=event_name)
            try:
                if self.root.winfo_exists():
                    self.root.after(0, fn)
            except Exception:
                pass

        def _on_hotkey():
            # 意図的な短間隔のAlt+Sを捨てない。GUI側の共通要求経路が
            # 撮影を直列化し、必要な分だけ上限付き待機キューへ積む。
            _post_to_gui(
                lambda: self.start_capture_flow(force_if_countdown=True, trigger="ALT_S"),
                "hotkey_start_capture",
            )

        self.hotkey = GlobalHotkey(
            on_hotkey=_on_hotkey,
            on_error=lambda msg: _post_to_gui(lambda: self.lbl_hotkey_status.config(text=msg, foreground="#CC0000")),
            recorder=self.trouble_recorder
        )
        self.hotkey.start()

        self.mouse_hook = GlobalRightClickHook(
            on_rclick=lambda: _post_to_gui(self.on_global_right_click, "on_global_right_click"),
            recorder=self.trouble_recorder,
            diagnostics=self.diagnostics,
            on_rclick_down=lambda x, y: _post_to_gui(
                lambda px=x, py=y: self.on_global_right_click_down(px, py),
                "on_global_right_click_down",
            ),
        )
        self.mouse_hook.start()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _set_snap_mode(self, enabled, source="MENU"):
        enabled = bool(enabled)
        if enabled == getattr(self, "snap_mode_enabled", False):
            self._update_snap_mode_button()
            return
        self.snap_mode_enabled = enabled
        self._update_snap_mode_button()
        self.diagnostics.record(
            "SNAP_MODE_ON" if enabled else "SNAP_MODE_OFF",
            reason_code=str(source or "MENU"),
        )

    def _update_snap_mode_button(self):
        button = getattr(self, "btn_window_snap", None)
        if not button:
            return
        enabled = bool(getattr(self, "snap_mode_enabled", False))
        try:
            button.config(
                text="ウィンドウ吸着モード: ON" if enabled else "ウィンドウ吸着モード: OFF",
                relief=tk.SUNKEN if enabled else tk.RAISED,
                bg="#17A2B8" if enabled else "#E0E0E0",
                fg="#FFFFFF" if enabled else "#333333",
                activebackground="#138496" if enabled else "#D0D0D0",
                activeforeground="#FFFFFF" if enabled else "#000000",
            )
        except Exception:
            pass

    def toggle_snap_mode(self):
        self._set_snap_mode(not self.snap_mode_enabled, "MENU")

    def _build_ui(self):
        style = ttk.Style()
        style.theme_use("clam")

        main_container = ttk.Frame(self.root, padding=10)
        main_container.pack(fill=tk.BOTH, expand=True)

        # 1. 最上部バー（タイトル ＆ 撮影ボタン）
        top_bar = ttk.Frame(main_container)
        top_bar.pack(fill=tk.X, pady=(0, 6))

        title_lbl = ttk.Label(top_bar, text="📸 プリセット スクリーンショット", font=("Meiryo UI", 12, "bold"))
        title_lbl.pack(side=tk.LEFT)

        self.btn_capture = tk.Button(
            top_bar,
            text="📸 撮影 (Alt + S)",
            bg="#28a745",
            fg="#FFFFFF",
            activebackground="#218838",
            activeforeground="#FFFFFF",
            font=("Meiryo UI", 10, "bold"),
            relief=tk.RAISED,
            padx=16,
            pady=4,
            command=lambda: self.start_capture_flow(force_if_countdown=True, trigger="BUTTON")
        )
        self.btn_capture.pack(side=tk.RIGHT)

        # 2. オプション設定バー（遅延撮影 ＆ 自動非表示）
        opt_bar = ttk.LabelFrame(main_container, text="撮影オプション", padding=(8, 4))
        opt_bar.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(opt_bar, text="撮影遅延:", font=("Meiryo UI", 9, "bold")).pack(side=tk.LEFT, padx=(0, 4))
        for sec, label in [(0, "なし"), (3, "3秒"), (5, "5秒"), (10, "10秒")]:
            rb = ttk.Radiobutton(
                opt_bar, text=label, value=sec,
                variable=self.delay_seconds_var
            )
            rb.pack(side=tk.LEFT, padx=(0, 6))

        ttk.Separator(opt_bar, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=6)

        self.btn_toggle_autohide = tk.Button(
            opt_bar,
            text="自動非表示: OFF",
            font=("Meiryo UI", 9, "bold"),
            bg="#E0E0E0",
            fg="#333333",
            relief=tk.RAISED,
            padx=8,
            pady=1,
            command=self._toggle_auto_hide_enabled
        )
        self.btn_toggle_autohide.pack(side=tk.LEFT, padx=(0, 8))

        ttk.Label(opt_bar, text="表示後:", font=("Meiryo UI", 9)).pack(side=tk.LEFT, padx=(0, 2))
        for sec, label in [(1, "1秒"), (2, "2秒"), (3, "3秒"), (5, "5秒"), (10, "10秒"), (30, "30秒"), (60, "60秒")]:
            rb = ttk.Radiobutton(
                opt_bar, text=label, value=sec,
                variable=self.auto_hide_seconds_var,
                command=self._on_auto_hide_seconds_changed
            )
            rb.pack(side=tk.LEFT, padx=(0, 4))

        # 3. 中央エリア（左: プリセット一覧 / 右: プリセット管理 ＆ 枠座標）
        content_frame = ttk.Frame(main_container)
        content_frame.pack(fill=tk.BOTH, expand=True)

        # --- 左側: プリセット一覧（常時見やすく1クリックで即反映） ---
        left_group = ttk.LabelFrame(content_frame, text="プリセット一覧 (1クリックで呼び出し)", padding=8)
        left_group.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 5))

        self.lbl_selection_count = ttk.Label(left_group, text="選択: 0件", font=("Meiryo UI", 9, "bold"))
        self.lbl_selection_count.pack(side=tk.BOTTOM, anchor=tk.W, pady=(4, 0))

        list_scroll = ttk.Scrollbar(left_group)
        list_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.preset_listbox = tk.Listbox(
            left_group,
            yscrollcommand=list_scroll.set,
            font=("Meiryo UI", 9),
            selectmode=tk.EXTENDED,
            exportselection=False
        )
        self.preset_listbox.pack(fill=tk.BOTH, expand=True)
        list_scroll.config(command=self.preset_listbox.yview)
        self.preset_listbox.bind("<<ListboxSelect>>", self._on_preset_select)
        self.preset_listbox.bind("<Button-1>", lambda event: self._on_preset_mouse_click(event, "single"))
        self.preset_listbox.bind("<Control-Button-1>", lambda event: self._on_preset_mouse_click(event, "toggle"))
        self.preset_listbox.bind("<Shift-Button-1>", lambda event: self._on_preset_mouse_click(event, "range"))
        self.preset_listbox.bind("<Up>", self._on_preset_arrow_key)
        self.preset_listbox.bind("<Down>", self._on_preset_arrow_key)
        self.preset_listbox.bind("<Shift-Up>", self._on_preset_shift_arrow_key)
        self.preset_listbox.bind("<Shift-Down>", self._on_preset_shift_arrow_key)
        self.root.bind_all("<Control-z>", self._undo_preset_change)
        self.root.bind_all("<Control-y>", self._redo_preset_change)

        # --- 右側: 選択中のプリセット設定 ＆ 管理操作 ---
        right_group = ttk.LabelFrame(content_frame, text="プリセット管理 / 枠位置", padding=8)
        right_group.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True, padx=(5, 0))

        ttk.Label(right_group, text="プリセット名:", font=("Meiryo UI", 9, "bold")).pack(anchor=tk.W)
        self.ent_preset_name = ttk.Entry(right_group, font=("Meiryo UI", 9))
        self.ent_preset_name.pack(fill=tk.X, pady=(1, 5))

        ttk.Label(right_group, text="メモ:", font=("Meiryo UI", 9, "bold")).pack(anchor=tk.W)
        self.ent_preset_memo = ttk.Entry(right_group, font=("Meiryo UI", 9))
        self.ent_preset_memo.pack(fill=tk.X, pady=(1, 5))

        # 撮影枠の色選択UI
        color_group = ttk.LabelFrame(right_group, text="撮影枠の色", padding=5)
        color_group.pack(fill=tk.X, pady=(0, 5))

        color_row = ttk.Frame(color_group)
        color_row.pack(fill=tk.X)

        self.lbl_color_swatch = tk.Label(
            color_row, text="   ", bg=self.current_frame_color,
            width=4, height=1, relief=tk.SOLID, borderwidth=1
        )
        self.lbl_color_swatch.pack(side=tk.LEFT, padx=(2, 6))

        self.ent_color_code = ttk.Entry(
            color_row, textvariable=self.frame_color_var,
            width=9, font=("Consolas", 9)
        )
        self.ent_color_code.pack(side=tk.LEFT, padx=(0, 6))
        self.ent_color_code.bind("<FocusOut>", lambda e: self._on_hex_entry_changed())
        self.ent_color_code.bind("<Return>", lambda e: self._on_hex_entry_changed())

        btn_pick_color = ttk.Button(
            color_row, text="色を選ぶ...", width=9,
            command=self._choose_frame_color
        )
        btn_pick_color.pack(side=tk.LEFT, padx=(0, 6))

        # クイックパレット（代表的な4色ボタン）
        for c_hex, c_tip in [("#00FF00", "緑"), ("#FF3333", "赤"), ("#0099FF", "青"), ("#FFCC00", "黄")]:
            btn_quick = tk.Button(
                color_row, bg=c_hex, width=2, height=1,
                relief=tk.GROOVE, borderwidth=1,
                command=lambda col=c_hex: self._set_current_frame_color(col)
            )
            btn_quick.pack(side=tk.LEFT, padx=1)

        # 撮影枠の透明度調整UI
        opacity_group = ttk.LabelFrame(right_group, text="撮影枠の透明度", padding=5)
        opacity_group.pack(fill=tk.X, pady=(0, 5))

        opacity_row = ttk.Frame(opacity_group)
        opacity_row.pack(fill=tk.X)

        self.scale_opacity = ttk.Scale(
            opacity_row, from_=15, to=100, orient=tk.HORIZONTAL,
            variable=self.frame_opacity_var,
            command=self._on_opacity_slider_changed
        )
        self.scale_opacity.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(2, 8))

        self.lbl_opacity_val = ttk.Label(
            opacity_row, text=f"{self.frame_opacity_var.get()}%",
            font=("Consolas", 9, "bold"), width=5
        )
        self.lbl_opacity_val.pack(side=tk.RIGHT, padx=(0, 2))

        # 枠の位置・サイズ表示
        coords_frame = ttk.LabelFrame(right_group, text="現在の撮影枠 位置とサイズ", padding=6)
        coords_frame.pack(fill=tk.X, pady=(0, 6))

        c_grid = ttk.Frame(coords_frame)
        c_grid.pack(fill=tk.X)
        ttk.Label(c_grid, text="X:").grid(row=0, column=0, sticky=tk.W)
        self.lbl_x = ttk.Label(c_grid, text="100 px", font=("Consolas", 9, "bold"), foreground="#0066CC")
        self.lbl_x.grid(row=0, column=1, padx=(2, 10), sticky=tk.W)

        ttk.Label(c_grid, text="Y:").grid(row=0, column=2, sticky=tk.W)
        self.lbl_y = ttk.Label(c_grid, text="100 px", font=("Consolas", 9, "bold"), foreground="#0066CC")
        self.lbl_y.grid(row=0, column=3, padx=(2, 10), sticky=tk.W)

        ttk.Label(c_grid, text="幅:").grid(row=1, column=0, sticky=tk.W)
        self.lbl_w = ttk.Label(c_grid, text="640 px", font=("Consolas", 9, "bold"), foreground="#0066CC")
        self.lbl_w.grid(row=1, column=1, padx=(2, 10), sticky=tk.W)

        ttk.Label(c_grid, text="高:").grid(row=1, column=2, sticky=tk.W)
        self.lbl_h = ttk.Label(c_grid, text="480 px", font=("Consolas", 9, "bold"), foreground="#0066CC")
        self.lbl_h.grid(row=1, column=3, padx=(2, 10), sticky=tk.W)

        frame_btn_box = ttk.Frame(coords_frame)
        frame_btn_box.pack(fill=tk.X, pady=(4, 0))

        self.btn_toggle_frame = ttk.Button(frame_btn_box, text="撮影枠を隠す", command=self.on_toggle_frame_clicked)
        self.btn_toggle_frame.pack(side=tk.LEFT, padx=(0, 4))

        btn_center = ttk.Button(frame_btn_box, text="中央へ戻す", width=10, command=self.reset_frame_to_center)
        btn_center.pack(side=tk.LEFT)

        self.btn_window_snap = tk.Button(
            frame_btn_box, text="ウィンドウ吸着モード: OFF", width=20,
            font=("Meiryo UI", 9, "bold"),
            relief=tk.RAISED, bd=2,
            command=self.toggle_snap_mode,
        )
        self.btn_window_snap.pack(side=tk.LEFT, padx=(6, 0))
        self._update_snap_mode_button()

        # プリセット操作ボタン群（新規・枠上書き・名前メモ変更・削除）
        action_group = ttk.LabelFrame(right_group, text="プリセット操作", padding=6)
        action_group.pack(fill=tk.X, pady=(2, 0))

        row1 = ttk.Frame(action_group)
        row1.pack(fill=tk.X, pady=(0, 4))

        btn_save_new = ttk.Button(row1, text="＋ 新規登録", command=self._save_new_preset)
        btn_save_new.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 3))

        self.btn_update_preset = tk.Button(
            row1,
            text="枠位置で上書き更新",
            bg="#FFC107",
            fg="#000000",
            activebackground="#E0A800",
            activeforeground="#000000",
            font=("Meiryo UI", 9, "bold"),
            relief=tk.RAISED,
            padx=4,
            pady=1,
            command=self._update_selected_preset_rect
        )
        self.btn_update_preset.pack(side=tk.RIGHT, fill=tk.X, expand=True, padx=(3, 0))

        row2 = ttk.Frame(action_group)
        row2.pack(fill=tk.X)

        self.btn_rename_preset = ttk.Button(row2, text="名前/メモ変更", command=self._rename_selected_preset)
        self.btn_rename_preset.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 3))

        self.btn_delete_preset = ttk.Button(row2, text="🗑 削除", command=self._delete_selected_preset)
        self.btn_delete_preset.pack(side=tk.RIGHT, fill=tk.X, expand=True, padx=(3, 0))

        row3 = ttk.Frame(action_group)
        row3.pack(fill=tk.X, pady=(4, 0))
        self.btn_preset_history = ttk.Button(row3, text="変更履歴...", command=self._show_preset_history)
        self.btn_preset_history.pack(fill=tk.X)

        # 4. 共通保存先フォルダバー（全プリセット共通）
        save_bar = ttk.LabelFrame(main_container, text="保存フォルダ (全プリセット共通)", padding=(8, 4))
        save_bar.pack(fill=tk.X, pady=(6, 4))

        folder_row = ttk.Frame(save_bar)
        folder_row.pack(fill=tk.X)

        self.lbl_save_folder_path = ttk.Label(folder_row, text=self.common_save_folder, font=("Meiryo UI", 8))
        self.lbl_save_folder_path.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))

        self.btn_browse_folder = ttk.Button(folder_row, text="フォルダ変更...", width=12, command=self._browse_common_folder)
        self.btn_browse_folder.pack(side=tk.RIGHT)

        explorer_row = ttk.Frame(save_bar)
        explorer_row.pack(fill=tk.X, pady=(4, 0))

        self.chk_show_in_explorer = ttk.Checkbutton(
            explorer_row,
            text="撮影後にExplorerで表示",
            variable=self.show_in_explorer_var,
            command=self._save_app_state
        )
        self.chk_show_in_explorer.pack(side=tk.LEFT)

        # 5. Privacy-Safe Diagnostic System V0.1
        diag_bar = ttk.LabelFrame(main_container, text="プライバシー安全診断 V0.1", padding=(8, 4))
        diag_bar.pack(fill=tk.X, pady=(4, 4))

        diag_row = ttk.Frame(diag_bar)
        diag_row.pack(fill=tk.X)

        self.lbl_diag_status = ttk.Label(diag_row, text="状態: 停止中", font=("Meiryo UI", 8))
        self.lbl_diag_status.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))

        self.btn_diag_start = tk.Button(
            diag_row,
            text="診断開始",
            font=("Meiryo UI", 9, "bold"),
            bg="#E0E0E0",
            fg="#000000",
            relief=tk.RAISED,
            padx=8,
            pady=1,
            command=self._start_privacy_diagnostics
        )
        self.btn_diag_start.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_diag_finish = ttk.Button(
            diag_row,
            text="診断終了・確認",
            state=tk.DISABLED,
            command=self._finish_privacy_diagnostics
        )
        self.btn_diag_finish.pack(side=tk.LEFT)

        # 6. 最下部ステータスバー
        status_bar = ttk.Frame(main_container, padding=(0, 2, 0, 0))
        status_bar.pack(fill=tk.X)

        self.lbl_hotkey_status = ttk.Label(
            status_bar,
            text="ホットキー: Alt + S 登録完了 (いつでも撮影可能)",
            font=("Meiryo UI", 8), foreground="#008800"
        )
        self.lbl_hotkey_status.pack(anchor=tk.W)

        format_info = f"形式: JPEG (品質 {self.jpeg_quality})"
        ttk.Label(status_bar, text=format_info, font=("Meiryo UI", 8), foreground="#666666").pack(anchor=tk.W)

        self.lbl_result = ttk.Label(
            status_bar,
            text="待機中: 右クリックでメニューと枠を表示・前面復帰します。Alt+S または [📸 撮影] で撮影します",
            font=("Meiryo UI", 9, "bold"), foreground="#003366"
        )
        self.lbl_result.pack(anchor=tk.W, pady=(1, 0))

    def _fit_control_window_to_content(self):
        """現在のウィジェット要求サイズから、起動時に全項目が見える大きさへ調整する。"""
        try:
            self.root.update_idletasks()
            required_width = max(720, self.root.winfo_reqwidth() + 8)
            required_height = max(630, self.root.winfo_reqheight() + 8)
            self.root.geometry(f"{required_width}x{required_height}")
        except Exception:
            # サイズ取得に失敗しても従来の初期サイズで起動を継続する。
            pass

    def _diagnostic_app_state(self):
        try:
            top_level_count = len(self._own_top_level_windows())
        except Exception:
            top_level_count = 0
        return {
            "app_instance_count": type(self)._instance_count,
            "capture_frame_instance_count": CaptureFrameWindow._instance_count,
            "self_top_level_count": top_level_count,
        }

    def _start_privacy_diagnostics(self):
        self.diagnostics.start()
        self.btn_diag_start.config(state=tk.DISABLED, bg="#DC3545", fg="#FFFFFF")
        self.btn_diag_finish.config(state=tk.NORMAL)
        self.lbl_diag_status.config(text="状態: 診断中（直前30秒を含む）", foreground="#CC0000")

    def _finish_privacy_diagnostics(self):
        payload = self.diagnostics.stop()
        payload, text_report, json_report, violations = self.diagnostics.make_snapshot(
            self._diagnostic_app_state(), payload=payload
        )
        self._diagnostic_preview_snapshot = (payload, text_report, json_report, violations)
        self.btn_diag_start.config(state=tk.NORMAL, bg="#E0E0E0", fg="#000000")
        self.btn_diag_finish.config(state=tk.DISABLED)
        self.lbl_diag_status.config(text="状態: 診断終了（未保存）", foreground="#006699")
        self._show_diagnostic_preview()

    def _show_diagnostic_preview(self):
        if not self._diagnostic_preview_snapshot:
            return
        _payload, text_report, _json_report, violations = self._diagnostic_preview_snapshot
        dialog = tk.Toplevel(self.root)
        dialog.title("プライバシー安全診断 — 内容確認")
        dialog.geometry("900x650")
        viewer = scrolledtext.ScrolledText(dialog, wrap=tk.NONE, font=("Consolas", 9))
        viewer.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        viewer.insert("1.0", text_report)
        viewer.config(state=tk.DISABLED)
        button_row = ttk.Frame(dialog, padding=(8, 0, 8, 8))
        button_row.pack(fill=tk.X)
        preview_status = ttk.Label(button_row, text="未保存")
        preview_status.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(button_row, text="診断TXTを保存", command=lambda: self._save_diagnostic_preview(True, False, preview_status, dialog)).pack(side=tk.LEFT)
        ttk.Button(button_row, text="診断JSONを保存", command=lambda: self._save_diagnostic_preview(False, True, preview_status, dialog)).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(button_row, text="閉じる", command=dialog.destroy).pack(side=tk.RIGHT)
        if violations:
            self.lbl_diag_status.config(text="状態: 保存不可（プライバシー検査NG）", foreground="#CC0000")

    def _save_diagnostic_preview(self, save_txt, save_json, preview_status=None, parent=None):
        kind = "TXT" if save_txt else "JSON"
        if not self._diagnostic_preview_snapshot:
            if preview_status:
                preview_status.config(text=f"DIAGNOSTIC_SAVE_FAILED ({kind})", foreground="#CC0000")
            messagebox.showerror("診断保存エラー", f"DIAGNOSTIC_SAVE_FAILED\n形式: {kind}", parent=parent)
            return
        payload, text_report, json_report, violations = self._diagnostic_preview_snapshot
        result = self.diagnostics.save_prebuilt_snapshot(
            DIAGNOSTICS_DIR, payload, text_report, json_report, violations,
            save_txt=save_txt, save_json=save_json,
        )
        if result.get("success"):
            filename = os.path.basename(result["written"][0]) if result.get("written") else ""
            success_text = f"保存成功: {kind} / {filename}"
            self.lbl_diag_status.config(text=success_text, foreground="#008800")
            if preview_status:
                preview_status.config(text=success_text, foreground="#008800")
            messagebox.showinfo("診断保存", success_text, parent=parent)
        else:
            reason = result.get("reason_code", "DIAGNOSTIC_SAVE_FAILED")
            failure_text = f"{reason} ({kind})"
            self.lbl_diag_status.config(text=failure_text, foreground="#CC0000")
            if preview_status:
                preview_status.config(text=failure_text, foreground="#CC0000")
            messagebox.showerror("診断保存エラー", failure_text, parent=parent)

    # --- 共通保存先フォルダの変更 ---
    def _browse_common_folder(self):
        initial = self.common_save_folder
        if not os.path.exists(initial):
            initial = DEFAULT_CAPTURE_DIR

        chosen = filedialog.askdirectory(
            parent=self.root,
            title="スクリーンショットの共通保存先フォルダを選択",
            initialdir=initial
        )
        if chosen:
            self.common_save_folder = os.path.normpath(chosen)
            self.lbl_save_folder_path.config(text=self.common_save_folder)
            self._save_app_state()

    # --- 撮影枠の色選択ハンドラ ---
    def _choose_frame_color(self):
        """カラーピッカーを開いて枠色を選択"""
        current = self.current_frame_color or "#00FF00"
        chosen = colorchooser.askcolor(
            color=current,
            title="撮影枠の色を選択",
            parent=self.root
        )
        if chosen and chosen[1]:
            self._set_current_frame_color(chosen[1].upper())

    def _set_current_frame_color(self, hex_color):
        """現在選択中の枠色を反映し、プレビューと撮影枠を更新"""
        if not hex_color:
            hex_color = "#00FF00"
        self.current_frame_color = hex_color
        self.frame_color_var.set(hex_color)
        if hasattr(self, "lbl_color_swatch"):
            self.lbl_color_swatch.config(bg=hex_color)
        self.capture_frame.set_color(hex_color)

    def _on_hex_entry_changed(self):
        """HEX直接入力時の検証と反映"""
        val = self.frame_color_var.get().strip()
        if not val.startswith("#"):
            val = "#" + val
        if len(val) == 7:
            try:
                # Tkinterで有効な色かテスト
                self.root.winfo_rgb(val)
                self._set_current_frame_color(val.upper())
                return
            except Exception:
                pass
        # 不正な値なら元の色に戻す
        self.frame_color_var.set(self.current_frame_color)

    def _on_opacity_slider_changed(self, val=None):
        """透明度スライダー操作時の即座反映"""
        try:
            opacity = int(float(self.frame_opacity_var.get()))
            opacity = max(15, min(100, opacity))
            if hasattr(self, "lbl_opacity_val"):
                self.lbl_opacity_val.config(text=f"{opacity}%")
            self.capture_frame.set_opacity(opacity)
        except Exception as e:
            pass

    # --- プリセット処理 ---
    def _load_presets(self):
        self.presets = []
        if os.path.exists(PRESETS_FILE):
            try:
                with open(PRESETS_FILE, "r", encoding="utf-8") as f:
                    self.presets = json.load(f)
            except Exception as e:
                print(f"プリセット読み込みエラー: {e}")

        if not self.presets:
            self.presets = [
                {
                    "id": "preset_sample_1",
                    "name": "YouTube最大画面",
                    "memo": "全画面表示用",
                    "x": 0, "y": 0, "width": 1920, "height": 1080,
                    "frame_color": "#00FF00"
                },
                {
                    "id": "preset_sample_2",
                    "name": "CrystalDiskInfo C",
                    "memo": "SSD健康状態確認",
                    "x": 100, "y": 100, "width": 800, "height": 650,
                    "frame_color": "#0099FF"
                }
            ]
            self._save_presets_to_file()

        self._refresh_preset_listbox()

    @staticmethod
    def _atomic_write_json(path, value):
        """同じフォルダの一時ファイルをfsync後、置換してJSONを安全に保存する。"""
        target = os.path.abspath(path)
        folder = os.path.dirname(target)
        os.makedirs(folder, exist_ok=True)
        temp_path = os.path.join(
            folder,
            f".{os.path.basename(target)}.{os.getpid()}.{time.time_ns()}.tmp"
        )
        try:
            with open(temp_path, "x", encoding="utf-8") as f:
                json.dump(value, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, target)
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    def _save_presets_to_file(self, presets=None):
        try:
            self._atomic_write_json(PRESETS_FILE, self.presets if presets is None else presets)
            return True
        except Exception as e:
            messagebox.showerror("エラー", f"プリセットの保存に失敗しました:\n{e}")
            return False

    @staticmethod
    def _preset_states_equal(left, right):
        return left == right

    def _read_preset_backup(self, path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                # Version 1以前にプリセット配列だけを保存した旧形式。
                data = {
                    "version": 0,
                    "operation": "旧形式バックアップ",
                    "target_count": len(data),
                    "presets": data,
                }
            if not isinstance(data, dict):
                return None
            presets = data.get("presets")
            if not isinstance(presets, list):
                return None
            try:
                modified = datetime.datetime.fromtimestamp(os.path.getmtime(path))
            except OSError:
                modified = datetime.datetime.min
            created_at = data.get("created_at")
            try:
                sort_datetime = datetime.datetime.fromisoformat(created_at) if created_at else modified
            except (TypeError, ValueError):
                sort_datetime = modified
            data.setdefault("version", 0)
            data.setdefault("created_at", modified.isoformat(timespec="milliseconds"))
            data.setdefault("display_datetime", modified.strftime("%Y/%m/%d %H:%M:%S"))
            data.setdefault("operation", "旧形式バックアップ")
            data.setdefault("target_count", len(presets))
            data["_path"] = path
            data["_sort_datetime"] = sort_datetime
            return data
        except Exception:
            return None

    def _reload_preset_history(self):
        """起動時および履歴変更後に、ディスク上の永続履歴を再構築する。"""
        if not os.path.isdir(PRESET_BACKUP_DIR):
            self.preset_history_entries = []
            return []
        entries = []
        for name in os.listdir(PRESET_BACKUP_DIR):
            if not name.lower().endswith(".json"):
                continue
            path = os.path.join(PRESET_BACKUP_DIR, name)
            data = self._read_preset_backup(path)
            if data is not None:
                entries.append(data)
        entries.sort(
            key=lambda item: (item.get("_sort_datetime", datetime.datetime.min), os.path.basename(item["_path"])),
            reverse=True,
        )
        self.preset_history_entries = entries[:PRESET_BACKUP_LIMIT]
        return self.preset_history_entries

    def _list_preset_backups(self):
        return self._reload_preset_history()

    def _create_preset_backup(self, presets, operation, target_count):
        """変更直前の状態を履歴へ追加する。同じ直前状態の連続重複は作らない。"""
        snapshot = copy.deepcopy(presets)
        existing = self._list_preset_backups()
        if existing and self._preset_states_equal(existing[0].get("presets"), snapshot):
            return existing[0]["_path"]

        now = datetime.datetime.now()
        stem = now.strftime("presets_%Y%m%d_%H%M%S_%f")
        path = os.path.join(PRESET_BACKUP_DIR, stem + ".json")
        suffix = 1
        while os.path.exists(path):
            path = os.path.join(PRESET_BACKUP_DIR, f"{stem}_{suffix:02d}.json")
            suffix += 1
        payload = {
            "version": 1,
            "created_at": now.isoformat(timespec="milliseconds"),
            "display_datetime": now.strftime("%Y/%m/%d %H:%M:%S"),
            "operation": operation,
            "target_count": int(target_count),
            "presets": snapshot,
        }
        self._atomic_write_json(path, payload)

        self._reload_preset_history()
        all_valid = []
        for name in os.listdir(PRESET_BACKUP_DIR):
            if not name.lower().endswith(".json"):
                continue
            entry = self._read_preset_backup(os.path.join(PRESET_BACKUP_DIR, name))
            if entry is not None:
                all_valid.append(entry)
        all_valid.sort(
            key=lambda item: (item.get("_sort_datetime", datetime.datetime.min), os.path.basename(item["_path"]))
        )
        for old_entry in all_valid[:-PRESET_BACKUP_LIMIT]:
            try:
                os.remove(old_entry["_path"])
            except OSError:
                pass
        if len(all_valid) > PRESET_BACKUP_LIMIT:
            self._reload_preset_history()
        return path

    def _current_preset_ui_state(self):
        return {
            "active_id": self.selected_preset_id,
            "selected_ids": set(self._selected_ids_from_listbox()),
        }

    def _restore_preset_ui(self, active_id=None, selected_ids=None):
        valid_ids = {p.get("id") for p in self.presets}
        selected_ids = set(selected_ids or ()) & valid_ids
        if active_id not in valid_ids:
            active_id = next(iter(selected_ids), None)
        if active_id is not None:
            selected_ids.add(active_id)
        self.selected_preset_id = active_id
        self.selected_preset_ids = selected_ids
        self._refresh_preset_listbox()
        if active_id is None:
            self.ent_preset_name.delete(0, tk.END)
            self.ent_preset_memo.delete(0, tk.END)
            self._update_selection_display()
            return
        for idx, preset in enumerate(self.displayed_presets):
            if preset.get("id") == active_id:
                self._apply_preset_by_index(idx)
                break

    def _commit_preset_change(self, operation, target_count, new_presets, active_id, selected_ids):
        before = copy.deepcopy(self.presets)
        after = copy.deepcopy(new_presets)
        if self._preset_states_equal(before, after):
            return False
        before_ui = self._current_preset_ui_state()
        after_ui = {"active_id": active_id, "selected_ids": set(selected_ids or ())}
        try:
            self._create_preset_backup(before, operation, target_count)
        except Exception as e:
            messagebox.showerror("バックアップエラー", f"変更前バックアップを作成できないため、保存を中止しました:\n{e}")
            return False
        if not self._save_presets_to_file(after):
            return False
        self.preset_undo_stack.append({
            "operation": operation,
            "target_count": target_count,
            "before": before,
            "after": after,
            "before_ui": before_ui,
            "after_ui": after_ui,
        })
        self.preset_redo_stack.clear()
        self.presets = after
        self._restore_preset_ui(active_id, selected_ids)
        return True

    def _apply_history_state(self, presets, operation, target_count, active_id=None, selected_ids=None):
        current = copy.deepcopy(self.presets)
        target = copy.deepcopy(presets)
        if self._preset_states_equal(current, target):
            return False
        try:
            self._create_preset_backup(current, operation, target_count)
        except Exception as e:
            messagebox.showerror("バックアップエラー", f"復元前バックアップを作成できないため、中止しました:\n{e}")
            return False
        if not self._save_presets_to_file(target):
            return False
        self.presets = target
        self._restore_preset_ui(active_id, selected_ids)
        return True

    def _undo_preset_change(self, event=None):
        if not self.preset_undo_stack:
            self.lbl_result.config(text="元に戻せる保存済みプリセット変更はありません。", foreground="#666666")
            return "break"
        entry = self.preset_undo_stack[-1]
        ui = entry["before_ui"]
        if self._apply_history_state(
            entry["before"], f"Undo前: {entry['operation']}", entry["target_count"],
            ui["active_id"], ui["selected_ids"]
        ):
            self.preset_undo_stack.pop()
            self.preset_redo_stack.append(entry)
            self.lbl_result.config(text=f"元に戻しました: {entry['operation']}", foreground="#006699")
        return "break"

    def _redo_preset_change(self, event=None):
        if not self.preset_redo_stack:
            self.lbl_result.config(text="やり直せるプリセット変更はありません。", foreground="#666666")
            return "break"
        entry = self.preset_redo_stack[-1]
        ui = entry["after_ui"]
        if self._apply_history_state(
            entry["after"], f"Redo前: {entry['operation']}", entry["target_count"],
            ui["active_id"], ui["selected_ids"]
        ):
            self.preset_redo_stack.pop()
            self.preset_undo_stack.append(entry)
            self.lbl_result.config(text=f"やり直しました: {entry['operation']}", foreground="#006699")
        return "break"

    def _restore_preset_backup(self, entry):
        current_ui = self._current_preset_ui_state()
        current = copy.deepcopy(self.presets)
        target = copy.deepcopy(entry.get("presets", []))
        if self._preset_states_equal(current, target):
            return False
        target_ids = {p.get("id") for p in target}
        active_id = self.selected_preset_id if self.selected_preset_id in target_ids else None
        selected_ids = current_ui["selected_ids"] & target_ids
        undo_entry = {
            "operation": "履歴から復元",
            "target_count": len(target),
            "before": current,
            "after": target,
            "before_ui": current_ui,
            "after_ui": {"active_id": active_id, "selected_ids": selected_ids},
        }
        if not self._apply_history_state(target, "履歴復元前", len(current), active_id, selected_ids):
            return False
        self.preset_undo_stack.append(undo_entry)
        self.preset_redo_stack.clear()
        return True

    def _show_preset_history(self):
        history = self._reload_preset_history()
        dialog = tk.Toplevel(self.root)
        dialog.title("プリセット変更履歴")
        dialog.geometry("620x360")
        dialog.transient(self.root)

        ttk.Label(dialog, text="新しい履歴から表示しています。復元地点を選択してください。", padding=8).pack(anchor=tk.W)
        columns = ("datetime", "operation", "count")
        tree = ttk.Treeview(dialog, columns=columns, show="headings", selectmode="browse")
        tree.heading("datetime", text="日時")
        tree.heading("operation", text="操作内容")
        tree.heading("count", text="対象")
        tree.column("datetime", width=155, anchor=tk.W)
        tree.column("operation", width=330, anchor=tk.W)
        tree.column("count", width=70, anchor=tk.CENTER)
        tree.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))
        for idx, entry in enumerate(history):
            tree.insert("", tk.END, iid=str(idx), values=(
                entry.get("display_datetime", entry.get("created_at", "")),
                entry.get("operation", "不明な変更"),
                f"{entry.get('target_count', 0)}件",
            ))

        button_row = ttk.Frame(dialog, padding=(8, 0, 8, 8))
        button_row.pack(fill=tk.X)

        def restore_selected():
            selected = tree.selection()
            if not selected:
                messagebox.showinfo("選択なし", "復元する履歴を選択してください。", parent=dialog)
                return
            entry = history[int(selected[0])]
            if not messagebox.askyesno(
                "履歴から復元",
                f"{entry.get('display_datetime', '')} の変更直前状態へ戻しますか？\n現在状態も自動バックアップされます。",
                parent=dialog,
            ):
                return
            if self._restore_preset_backup(entry):
                self.lbl_result.config(text="変更履歴からプリセットを復元しました。", foreground="#006699")
                dialog.destroy()

        ttk.Button(button_row, text="この状態へ戻す", command=restore_selected).pack(side=tk.RIGHT)
        ttk.Button(button_row, text="閉じる", command=dialog.destroy).pack(side=tk.RIGHT, padx=(0, 6))
        if history:
            tree.selection_set("0")
            tree.focus("0")
        dialog.grab_set()

    @staticmethod
    def _normalized_preset_name(name):
        """日本語照合用に幅・大小文字・かな種別・小書き仮名を正規化する。"""
        normalized = unicodedata.normalize("NFKC", str(name or "")).casefold().strip()
        chars = []
        small_kana = str.maketrans("ぁぃぅぇぉっゃゅょゎゕゖ", "あいうえおつやゆよわかけ")
        for char in normalized:
            code = ord(char)
            if 0x30A1 <= code <= 0x30F6:
                char = chr(code - 0x60)
            chars.append(char)
        return "".join(chars).translate(small_kana)

    @classmethod
    def _preset_name_group(cls, name):
        normalized = cls._normalized_preset_name(name)
        if not normalized:
            return 3
        first = normalized[0]
        if first.isascii() and first.isalnum():
            return 0
        if "ぁ" <= first <= "ゖ" or first in "ーゝゞ":
            return 1
        return 2

    @classmethod
    def _compare_preset_names(cls, left, right):
        left_name = cls._normalized_preset_name(left.get("name", ""))
        right_name = cls._normalized_preset_name(right.get("name", ""))
        left_group = cls._preset_name_group(left_name)
        right_group = cls._preset_name_group(right_name)
        if left_group != right_group:
            return -1 if left_group < right_group else 1

        comparison = 0
        if os.name == "nt":
            try:
                # 大小文字・全半角・ひらがな/カタカナ差を無視したja-JP照合。
                flags = 0x00000001 | 0x00010000 | 0x00020000
                result = ctypes.windll.kernel32.CompareStringEx(
                    "ja-JP", flags,
                    left_name, len(left_name), right_name, len(right_name),
                    None, None, 0
                )
                if result in (1, 2, 3):
                    comparison = result - 2
            except Exception:
                comparison = 0
        if comparison == 0:
            comparison = (left_name > right_name) - (left_name < right_name)
        if comparison == 0:
            left_id = str(left.get("id", ""))
            right_id = str(right.get("id", ""))
            comparison = (left_id > right_id) - (left_id < right_id)
        return comparison

    @staticmethod
    def _preset_list_text_color(frame_color):
        """保存色は変えず、明るい緑だけ一覧用の濃い緑へ変換する。"""
        color = str(frame_color or "#00FF00").upper()
        if len(color) == 7 and color.startswith("#"):
            try:
                red, green, blue = (int(color[i:i + 2], 16) for i in (1, 3, 5))
                if green >= 160 and green >= red * 1.35 and green >= blue * 1.35:
                    return "#007A00"
            except ValueError:
                pass
        return frame_color or "#00FF00"

    def _selected_ids_from_listbox(self):
        return {
            self.displayed_presets[idx].get("id")
            for idx in self.preset_listbox.curselection()
            if 0 <= idx < len(self.displayed_presets)
        }

    def _update_selection_display(self):
        count = len(self.selected_preset_ids)
        if hasattr(self, "lbl_selection_count"):
            self.lbl_selection_count.config(text=f"選択: {count}件")
        if hasattr(self, "btn_update_preset"):
            text = f"{count}件を上書き更新" if count > 1 else "枠位置で上書き更新"
            self.btn_update_preset.config(text=text)

    def _refresh_preset_listbox(self):
        selected_ids = set(getattr(self, "selected_preset_ids", set()))
        active_id = self.selected_preset_id
        self.displayed_presets = sorted(self.presets, key=cmp_to_key(self._compare_preset_names))
        self.preset_listbox.delete(0, tk.END)
        active_index = None
        for idx, p in enumerate(self.displayed_presets):
            color = p.get("frame_color") or "#00FF00"
            text = f"■ {p.get('name', '無題')} ({p.get('width')}x{p.get('height')})"
            self.preset_listbox.insert(tk.END, text)
            try:
                self.preset_listbox.itemconfig(idx, fg=self._preset_list_text_color(color))
            except Exception:
                pass
            preset_id = p.get("id")
            if preset_id in selected_ids:
                self.preset_listbox.selection_set(idx)
            if preset_id == active_id:
                active_index = idx
        if active_index is not None:
            self.preset_listbox.activate(active_index)
            self.preset_listbox.selection_anchor(active_index)
            self.selection_anchor_index = active_index
            self.preset_listbox.see(active_index)
        self.selected_preset_ids = self._selected_ids_from_listbox()
        self._update_selection_display()

    def _on_preset_select(self, event):
        sel = self.preset_listbox.curselection()
        self.selected_preset_ids = self._selected_ids_from_listbox()
        self._update_selection_display()
        if not sel:
            self.selected_preset_id = None
            return
        try:
            idx = self.preset_listbox.index(tk.ACTIVE)
        except Exception:
            idx = sel[-1]
        if idx not in sel:
            idx = sel[-1]
            self.preset_listbox.activate(idx)
        try:
            self.selection_anchor_index = self.preset_listbox.index(tk.ANCHOR)
        except Exception:
            self.selection_anchor_index = idx
        self._apply_preset_by_index(idx)

    def _on_preset_mouse_click(self, event, mode):
        if not self.displayed_presets:
            return "break"
        idx = max(0, min(len(self.displayed_presets) - 1, self.preset_listbox.nearest(event.y)))
        self.preset_listbox.focus_set()

        if mode == "range":
            anchor = self.selection_anchor_index
            if anchor is None or not (0 <= anchor < len(self.displayed_presets)):
                anchor = idx
                self.selection_anchor_index = anchor
            self.preset_listbox.selection_clear(0, tk.END)
            self.preset_listbox.selection_set(min(anchor, idx), max(anchor, idx))
            active_idx = idx
        elif mode == "toggle":
            if self.preset_listbox.selection_includes(idx):
                self.preset_listbox.selection_clear(idx)
                remaining = self.preset_listbox.curselection()
                active_idx = remaining[-1] if remaining else None
            else:
                self.preset_listbox.selection_set(idx)
                active_idx = idx
            if self.selection_anchor_index is None:
                self.selection_anchor_index = idx
        else:
            self.preset_listbox.selection_clear(0, tk.END)
            self.preset_listbox.selection_set(idx)
            self.preset_listbox.selection_anchor(idx)
            self.selection_anchor_index = idx
            active_idx = idx

        self.selected_preset_ids = self._selected_ids_from_listbox()
        self._update_selection_display()
        if active_idx is None:
            self.selected_preset_id = None
        else:
            self.preset_listbox.activate(active_idx)
            self.preset_listbox.see(active_idx)
            self._apply_preset_by_index(active_idx)
        return "break"

    def _apply_preset_by_index(self, idx):
        if idx < 0 or idx >= len(self.displayed_presets):
            return
        p = self.displayed_presets[idx]
        self.selected_preset_id = p.get("id")

        self.ent_preset_name.delete(0, tk.END)
        self.ent_preset_name.insert(0, p.get("name", ""))

        self.ent_preset_memo.delete(0, tk.END)
        self.ent_preset_memo.insert(0, p.get("memo", ""))

        # プリセットに保存された枠色（未設定なら標準の緑 #00FF00）を復元
        color = p.get("frame_color") or "#00FF00"
        self._set_current_frame_color(color)

        # プリセットに保存された透明度（未設定なら100%）を復元
        opacity = p.get("frame_opacity", 100)
        try:
            opacity = max(15, min(100, int(opacity)))
        except Exception:
            opacity = 100
        self.frame_opacity_var.set(opacity)
        if hasattr(self, "lbl_opacity_val"):
            self.lbl_opacity_val.config(text=f"{opacity}%")
        self.capture_frame.set_opacity(opacity)

        self._show_frame_internal()

        x = p.get("x", 100)
        y = p.get("y", 100)
        w = p.get("width", 640)
        h = p.get("height", 480)
        self.capture_frame.set_bounds(x, y, w, h)

        self.lbl_result.config(text=f"プリセット「{p.get('name')}」を適用しました (位置: {x},{y}  サイズ: {w}x{h}  枠色: {color}  透明度: {opacity}%)")
        self.last_activity_time = time.time()

    def _move_active_preset(self, direction, extend_selection=False):
        if not self.displayed_presets:
            return "break"
        selected = self.preset_listbox.curselection()
        try:
            current = self.preset_listbox.index(tk.ACTIVE)
        except Exception:
            current = selected[-1] if selected else (0 if direction > 0 else len(self.displayed_presets) - 1)
        target = max(0, min(len(self.displayed_presets) - 1, current + direction))

        if extend_selection:
            anchor = self.selection_anchor_index
            if anchor is None or not (0 <= anchor < len(self.displayed_presets)):
                anchor = current
                self.selection_anchor_index = anchor
            self.preset_listbox.selection_clear(0, tk.END)
            self.preset_listbox.selection_set(min(anchor, target), max(anchor, target))
        else:
            self.selection_anchor_index = target
            self.preset_listbox.selection_clear(0, tk.END)
            self.preset_listbox.selection_set(target)
            self.preset_listbox.selection_anchor(target)

        self.preset_listbox.activate(target)
        self.preset_listbox.see(target)
        self.selected_preset_ids = self._selected_ids_from_listbox()
        self._update_selection_display()
        self._apply_preset_by_index(target)
        return "break"

    def _on_preset_arrow_key(self, event):
        return self._move_active_preset(-1 if event.keysym == "Up" else 1, False)

    def _on_preset_shift_arrow_key(self, event):
        return self._move_active_preset(-1 if event.keysym == "Up" else 1, True)

    def _save_new_preset(self):
        name = self.ent_preset_name.get().strip()
        if not name:
            messagebox.showwarning("入力不足", "プリセット名を入力してください。")
            return

        now_id = "preset_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        color = self.current_frame_color or "#00FF00"
        opacity = self.frame_opacity_var.get()
        new_preset = {
            "id": now_id,
            "name": name,
            "memo": self.ent_preset_memo.get().strip(),
            "x": self.capture_frame.curr_x,
            "y": self.capture_frame.curr_y,
            "width": self.capture_frame.curr_w,
            "height": self.capture_frame.curr_h,
            "frame_color": color,
            "frame_opacity": opacity
        }
        new_presets = copy.deepcopy(self.presets)
        new_presets.append(new_preset)
        if self._commit_preset_change("プリセット新規作成", 1, new_presets, now_id, {now_id}):
            self.lbl_result.config(text=f"新規プリセット「{name}」を登録しました (色: {color}  透明度: {opacity}%)")
            self.last_mouse_move_time = time.time()

    def _update_selected_preset_rect(self):
        if not self.selected_preset_id:
            messagebox.showinfo("選択なし", "更新するプリセットを一覧から選んでください。")
            return

        target_ids = self._selected_ids_from_listbox()
        if not target_ids:
            target_ids = {self.selected_preset_id}
        targets = [p for p in self.presets if p.get("id") in target_ids]
        if not targets: return
        name = self.ent_preset_name.get().strip()
        if not name:
            messagebox.showwarning("入力不足", "プリセット名を入力してください。")
            return

        count = len(targets)
        if count > 1 and not messagebox.askyesno(
            "複数プリセットの上書き確認",
            f"{count}件のプリセットを上書き更新します。\nこの操作を実行しますか？",
            parent=self.root,
        ):
            return

        color = self.current_frame_color or "#00FF00"
        opacity = self.frame_opacity_var.get()
        memo = self.ent_preset_memo.get().strip()
        new_presets = copy.deepcopy(self.presets)
        for target in new_presets:
            if target.get("id") not in target_ids:
                continue
            target["name"] = name
            target["memo"] = memo
            target["x"] = self.capture_frame.curr_x
            target["y"] = self.capture_frame.curr_y
            target["width"] = self.capture_frame.curr_w
            target["height"] = self.capture_frame.curr_h
            target["frame_color"] = color
            target["frame_opacity"] = opacity

        operation = f"{count}件を上書き更新" if count > 1 else "1件を上書き更新"
        if self._commit_preset_change(
            operation, count, new_presets, self.selected_preset_id, target_ids
        ):
            subject = f"{count}件のプリセット" if count > 1 else f"プリセット「{name}」"
            self.lbl_result.config(text=f"{subject}の枠位置・サイズ・色・透明度を上書き更新しました (色: {color}  透明度: {opacity}%)")
            self.last_mouse_move_time = time.time()

    def _rename_selected_preset(self):
        if not self.selected_preset_id:
            messagebox.showinfo("選択なし", "変更するプリセットを一覧から選んでください。")
            return

        target = None
        for p in self.presets:
            if p.get("id") == self.selected_preset_id:
                target = p
                break

        if not target: return
        name = self.ent_preset_name.get().strip()
        if not name:
            messagebox.showwarning("入力不足", "プリセット名を入力してください。")
            return

        color = self.current_frame_color or target.get("frame_color", "#00FF00")
        opacity = self.frame_opacity_var.get()
        new_presets = copy.deepcopy(self.presets)
        for changed in new_presets:
            if changed.get("id") == self.selected_preset_id:
                changed["name"] = name
                changed["memo"] = self.ent_preset_memo.get().strip()
                changed["frame_color"] = color
                changed["frame_opacity"] = opacity
                break

        if self._commit_preset_change(
            "名前・メモ変更", 1, new_presets,
            self.selected_preset_id, {self.selected_preset_id}
        ):
            self.lbl_result.config(text=f"プリセットの名前/メモ/色/透明度を更新しました (色: {color}  透明度: {opacity}%)")

    def _delete_selected_preset(self):
        target_ids = self._selected_ids_from_listbox()
        if not target_ids and self.selected_preset_id:
            target_ids = {self.selected_preset_id}
        valid_ids = {p.get("id") for p in self.presets}
        target_ids &= valid_ids
        if not target_ids:
            messagebox.showinfo("選択なし", "削除するプリセットを一覧から選んでください。")
            return

        count = len(target_ids)
        selected_display_indices = [
            idx for idx, p in enumerate(self.displayed_presets) if p.get("id") in target_ids
        ]
        nearest_index = min(selected_display_indices) if selected_display_indices else 0
        target_name = next(
            (p.get("name", "無題") for p in self.presets if p.get("id") in target_ids),
            "無題",
        )
        if count > 1:
            prompt = f"選択した{count}件のプリセットを削除します。\nよろしいですか？\n\n削除後もCtrl+Zで元に戻せます。"
        else:
            prompt = f"プリセット「{target_name}」を削除しますか？\n削除後もCtrl+Zで元に戻せます。"

        ok = messagebox.askyesno(
            "削除確認",
            prompt,
            parent=self.root
        )
        if not ok:
            return

        new_presets = [
            copy.deepcopy(p) for p in self.presets if p.get("id") not in target_ids
        ]
        remaining_displayed = sorted(new_presets, key=cmp_to_key(self._compare_preset_names))
        if remaining_displayed:
            nearest_index = min(nearest_index, len(remaining_displayed) - 1)
            next_active_id = remaining_displayed[nearest_index].get("id")
            next_selected_ids = {next_active_id}
        else:
            next_active_id = None
            next_selected_ids = set()

        operation = f"{count}件を削除" if count > 1 else "プリセット削除"
        if self._commit_preset_change(
            operation, count, new_presets, next_active_id, next_selected_ids
        ):
            if count > 1:
                self.lbl_result.config(text=f"選択した{count}件のプリセットを削除しました")
            else:
                self.lbl_result.config(text=f"プリセット「{target_name}」を削除しました")

    # --- 撮影枠の表示・非表示・自動非表示ロジック ---
    def on_frame_updated(self, x, y, w, h):
        self.lbl_x.config(text=f"{x} px")
        self.lbl_y.config(text=f"{y} px")
        self.lbl_w.config(text=f"{w} px")
        self.lbl_h.config(text=f"{h} px")
        self._reset_auto_hide_timer("FRAME_ACTIVITY")

    def _on_user_activity(self, event=None):
        """Full Menuや撮影枠での入力をAuto Hideの活動として記録する。"""
        self._reset_auto_hide_timer("MENU_ACTIVITY")

    def _reset_auto_hide_timer(self, reason="ACTIVITY"):
        self.last_activity_time = time.time()
        self.auto_hide_generation += 1
        try:
            timeout_ms = max(0, int(self.auto_hide_seconds_var.get()) * 1000)
        except Exception:
            timeout_ms = 0
        self.diagnostics.record_timer_schedule(self.auto_hide_generation, timeout_ms)

    def _toggle_auto_hide_enabled(self):
        cur = self.auto_hide_enabled_var.get()
        new_val = not cur
        self.auto_hide_enabled_var.set(new_val)
        self._update_auto_hide_btn_appearance()
        self._reset_auto_hide_timer("AUTOHIDE_TOGGLE")
        self._save_app_state()

    def _update_auto_hide_btn_appearance(self):
        if self.auto_hide_enabled_var.get():
            self.btn_toggle_autohide.config(
                text="自動非表示: ON",
                bg="#17a2b8",
                fg="#FFFFFF",
                activebackground="#138496",
                activeforeground="#FFFFFF"
            )
        else:
            self.btn_toggle_autohide.config(
                text="自動非表示: OFF",
                bg="#E0E0E0",
                fg="#333333",
                activebackground="#D0D0D0",
                activeforeground="#000000"
            )

    def _on_auto_hide_seconds_changed(self):
        self._reset_auto_hide_timer("AUTOHIDE_SECONDS")
        self._save_app_state()

    def on_frame_close_button_clicked(self):
        self._hide_frame_internal()

    def on_toggle_frame_clicked(self):
        if self.frame_visible:
            self._hide_frame_internal()
        else:
            self._show_frame_internal()
            self.last_activity_time = time.time()

    def _classify_right_click_surface(self, x, y):
        resolver = getattr(self, "shell_surface_resolver", None)
        if resolver is None:
            return "UNKNOWN"
        try:
            return str(resolver.classify(int(x), int(y)) or "UNKNOWN")
        except Exception:
            return "UNKNOWN"

    def _is_taskbar_or_tray_point(self, x, y):
        """タスクバー／通知領域の判定。自己トレイ除外は行わない。"""
        surface = self._classify_right_click_surface(x, y)
        if surface in {"TASKBAR", "NOTIFICATION_AREA"}:
            return True
        return False

    def _resolve_right_click_target(self, x, y):
        surface = self._classify_right_click_surface(x, y)
        if surface in {"DESKTOP", "TASKBAR", "NOTIFICATION_AREA"}:
            monitor_resolver = getattr(self, "monitor_area_resolver", None)
            if monitor_resolver is None:
                return {"valid": False, "reason": "MONITOR_RESOLVER_UNAVAILABLE"}
            use_work_area = surface == "DESKTOP"
            candidate = monitor_resolver.resolve_at_point(int(x), int(y), use_work_area)
            if not candidate.get("valid"):
                return candidate
            candidate["classification"] = "DESKTOP" if use_work_area else "TASKBAR"
            candidate["snap_reason"] = (
                "RIGHT_CLICK_SNAP_DESKTOP_WORKAREA"
                if use_work_area else "RIGHT_CLICK_SNAP_FULL_MONITOR"
            )
            return candidate
        # 通常アプリ／ダイアログは既存の外形解決をそのまま利用する。
        try:
            return self.window_picker_resolver.resolve_at_point(
                int(x), int(y), self._window_picker_excluded_hwnds()
            )
        except Exception:
            return {"valid": False, "reason": "RESOLVE_EXCEPTION"}

    def _perform_right_click_snap(self, x, y):
        """DOWN位置で一度だけ候補を解決し、既存Menu/Frameへ反映する。"""
        candidate = self._resolve_right_click_target(x, y)
        snap_reason = candidate.get("snap_reason") if candidate.get("valid") else None
        self.diagnostics.record(
            "RIGHT_CLICK_SNAP_REQUEST",
            x=int(x), y=int(y),
            reason_code=snap_reason or ("OK" if candidate.get("valid") else candidate.get("reason", "INVALID_TARGET")),
        )
        self._show_app_windows("RIGHT_CLICK_SNAP")
        self._reset_auto_hide_timer("RIGHT_CLICK_SNAP")
        if not candidate.get("valid"):
            self.diagnostics.record(
                "RIGHT_CLICK_SNAP_INVALID",
                target_classification="INVALID",
                reason_code=candidate.get("reason", "INVALID_TARGET"),
            )
            return
        self.capture_frame.set_bounds(
            candidate["x"], candidate["y"], candidate["width"], candidate["height"]
        )
        self.diagnostics.record(
            "RIGHT_CLICK_SNAP_CONFIRM",
            x=candidate["x"], y=candidate["y"],
            width=candidate["width"], height=candidate["height"],
            target_classification=candidate.get("classification", "TOP_LEVEL"),
            rect_source=candidate.get("source", "UNKNOWN"),
            reason_code=snap_reason or "OK",
        )

    def on_global_right_click_down(self, x, y):
        """右クリックDOWNを早期に受け、ON時だけその位置へ吸着する。"""
        now = time.time()
        if getattr(self, "window_picker_active", False):
            self._finish_window_picker(False, "RIGHT_CLICK")
            self._right_click_suppress_up_until = now + 0.5
            return
        if now - getattr(self, "_right_click_down_last_time", 0.0) < 0.25:
            self._right_click_suppress_up_until = now + 0.35
            self.diagnostics.increment("debounce_rejected_count")
            self.diagnostics.record(
                "RIGHT_TOGGLE_DEBOUNCED", accepted=False, rejected=True,
                reason_code="RIGHT_CLICK_DEBOUNCED",
            )
            return
        self._right_click_down_last_time = now
        if not getattr(self, "snap_mode_enabled", False):
            # OFF時は既存のUP側表示経路へ任せる。自己トレイを持たないため、
            # 通知領域だけを特別扱いして抑止する必要はない。
            return
        self._right_click_suppress_up_until = now + 0.5
        self.diagnostics.increment("debounce_accepted_count")
        self.diagnostics.increment("actual_toggle_execution_count")
        self._perform_right_click_snap(x, y)

    def on_global_right_click(self):
        """OFF時は従来どおりUPで表示、ON時はDOWN処理の重複を無視する。"""
        # picker中は右クリックをキャンセル操作として消費する。
        if getattr(self, "window_picker_active", False):
            self._finish_window_picker(False, "RIGHT_CLICK")
            return
        now = time.time()
        if now < getattr(self, "window_picker_just_cancelled_until", 0.0):
            return
        if now < getattr(self, "_right_click_suppress_up_until", 0.0):
            return
        elapsed = now - self.last_rclick_time
        if self.trouble_recorder:
            self.trouble_recorder.record_event("handler_enter", last_rclick_elapsed=f"{elapsed:.3f}s")
        # 0.25秒以内のチャタリング・二重検知を防止
        if elapsed < 0.25:
            self.diagnostics.increment("debounce_rejected_count")
            self.diagnostics.record(
                "RIGHT_TOGGLE_DEBOUNCED", accepted=False, rejected=True,
                reason_code="RIGHT_CLICK_DEBOUNCED",
            )
            if self.trouble_recorder:
                self.trouble_recorder.record_event("debounced", reason="under_threshold", elapsed=f"{elapsed:.3f}s")
            return
        self.last_rclick_time = now
        self.diagnostics.increment("debounce_accepted_count")
        self.diagnostics.increment("actual_toggle_execution_count")
        self.diagnostics.record("RIGHT_TOGGLE_ACCEPTED", accepted=True, rejected=False, reason_code="OK")
        if self.trouble_recorder:
            self.trouble_recorder.record_event("accepted", action="show_app_windows")

        self._show_app_windows("RIGHT_CLICK")
        self._reset_auto_hide_timer("RIGHT_CLICK")

    def _release_menu_topmost(self):
        try:
            if self.root.winfo_exists():
                self.root.attributes("-topmost", False)
        except Exception:
            pass

    def _show_app_windows(self, reason="UNKNOWN"):
        """Full Menuと撮影枠を一体で表示し、永続化しない前面化を行う。"""
        if self.trouble_recorder:
            try:
                mv = bool(self.root.winfo_viewable())
            except Exception:
                mv = False
            self.trouble_recorder.record_event("show_app_windows_begin", menu_visible=mv, frame_visible=self.frame_visible)
        try:
            self.root.deiconify()
            if self.trouble_recorder:
                self.trouble_recorder.record_event("menu_deiconify")
            self.root.lift()
            if self.trouble_recorder:
                self.trouble_recorder.record_event("menu_lift")
            self.root.attributes("-topmost", True)
            self.root.after(80, self._release_menu_topmost)
        except Exception:
            pass
        self._show_frame_internal(reason)
        try:
            self.capture_frame.lift()
            if self.trouble_recorder:
                self.trouble_recorder.record_event("frame_lift")
        except Exception:
            pass
        if self.trouble_recorder:
            self.trouble_recorder.record_event("show_app_windows_end")
        self.diagnostics.record("RIGHT_SHOW_EXECUTED", reason_code=reason)

    def _hide_app_windows(self, reason="UNKNOWN"):
        """Full Menuと撮影枠を隠し、通常のタスクバー復元アンカーを残す。

        `withdraw()` はWindowsのタスクバー項目まで消すため、自動非表示では
        使用しない。通常のiconifyならユーザーはタスクバーから復元できる。
        """
        if self.trouble_recorder:
            try:
                mv = bool(self.root.winfo_viewable())
            except Exception:
                mv = False
            self.trouble_recorder.record_event("hide_app_windows_begin", menu_visible=mv, frame_visible=self.frame_visible)
        self._hide_frame_internal(reason)
        try:
            iconify = getattr(self.root, "iconify", None)
            if callable(iconify):
                iconify()
            else:
                # 合成テスト用rootなどがiconifyを持たない場合も、Tkの
                # 通常最小化状態へ寄せる。withdrawへの退避は行わない。
                state = getattr(self.root, "state", None)
                if callable(state):
                    state("iconic")
            if self.trouble_recorder:
                self.trouble_recorder.record_event("menu_iconify")
        except Exception:
            pass
        if self.trouble_recorder:
            self.trouble_recorder.record_event("hide_app_windows_end")

    def _show_frame_internal(self, reason="UNKNOWN"):
        frame_id = getattr(self.capture_frame, "diagnostic_frame_id", "FRAME0")
        self.diagnostics.record("FRAME_SHOW_REQUEST", reason_code=reason, frame_id=frame_id)
        if not self.frame_visible:
            self.capture_frame.deiconify()
            self.frame_visible = True
            self.btn_toggle_frame.config(text="撮影枠を隠す")
            self.diagnostics.increment("frame_show_count")
            self.diagnostics.record("FRAME_SHOW", reason_code=reason, frame_id=frame_id)
            if hasattr(self, "trouble_recorder") and self.trouble_recorder:
                self.trouble_recorder.record_event("frame_deiconify")

    def _hide_frame_internal(self, reason="UNKNOWN"):
        frame_id = getattr(self.capture_frame, "diagnostic_frame_id", "FRAME0")
        self.diagnostics.record("FRAME_HIDE_REQUEST", reason_code=reason, frame_id=frame_id)
        if self.frame_visible:
            self.capture_frame.withdraw()
            self.frame_visible = False
            self.btn_toggle_frame.config(text="撮影枠を表示")
            self.diagnostics.increment("frame_hide_count")
            self.diagnostics.record("FRAME_HIDE", reason_code=reason, frame_id=frame_id)
            if hasattr(self, "trouble_recorder") and self.trouble_recorder:
                self.trouble_recorder.record_event("frame_withdraw")

    def reset_frame_to_center(self):
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        default_w, default_h = 640, 480
        cx = (screen_w - default_w) // 2
        cy = (screen_h - default_h) // 2
        self.capture_frame.set_bounds(cx, cy, default_w, default_h)
        self._show_frame_internal()
        self.last_activity_time = time.time()

    # --- ウィンドウ自動選択（通常撮影とは別の明示的な一時モード） ---
    def _window_picker_excluded_hwnds(self):
        """自アプリのtop-levelとpicker枠をWindowFromPointの候補から除外する。"""
        excluded = set()
        for window in self._own_top_level_windows():
            try:
                if window.winfo_exists():
                    excluded.add(int(window.winfo_id()))
            except Exception:
                pass
        try:
            if self.window_picker_highlight and self.window_picker_highlight.winfo_exists():
                excluded.add(int(self.window_picker_highlight.winfo_id()))
        except Exception:
            pass
        return excluded

    def _window_picker_resolve(self, x, y):
        """ハイライトを一時的に消してからカーソル下のtop-levelを解決する。"""
        highlight = self.window_picker_highlight
        try:
            if highlight and highlight.winfo_exists():
                highlight.withdraw()
                highlight.update_idletasks()
            return self.window_picker_resolver.resolve_at_point(
                x, y, self._window_picker_excluded_hwnds()
            )
        except Exception:
            return {"valid": False, "reason": "RESOLVE_EXCEPTION"}

    def _window_picker_show_candidate(self, candidate):
        highlight = self.window_picker_highlight
        if not highlight or not highlight.winfo_exists():
            return
        if candidate and candidate.get("valid"):
            try:
                highlight.set_bounds(
                    candidate["x"], candidate["y"],
                    candidate["width"], candidate["height"],
                )
            except Exception:
                highlight.withdraw()
        else:
            try:
                highlight.withdraw()
            except Exception:
                pass

    def _window_picker_record_invalid(self, reason):
        reason = str(reason or "INVALID_TARGET")
        if reason == self.window_picker_last_invalid_reason:
            return
        self.window_picker_last_invalid_reason = reason
        self.diagnostics.record(
            "WINDOW_PICKER_INVALID_TARGET",
            reason_code=reason,
            target_classification="INVALID",
        )

    def _post_window_picker_event(self, event_name, x, y):
        """低レベルhookからTkメインスレッドへ安全にイベントを渡す。"""
        try:
            if self.root.winfo_exists():
                self.root.after(
                    0, lambda e=event_name, px=int(x), py=int(y):
                    self._handle_window_picker_event(e, px, py)
                )
        except Exception:
            pass

    def start_window_picker(self):
        """明示ボタンからpickerを開始する。通常の右クリックや撮影は変更しない。"""
        if self.window_picker_active:
            return
        try:
            prior_frame_visible = bool(
                self.frame_visible and self.capture_frame.winfo_viewable()
            )
        except Exception:
            prior_frame_visible = bool(self.frame_visible)
        try:
            prior_root_visible = bool(self.root.winfo_viewable())
        except Exception:
            prior_root_visible = True
        self.window_picker_prior_state = {
            "frame_visible": prior_frame_visible,
            "root_visible": prior_root_visible,
            "geometry": tuple(self.capture_frame.get_capture_rect()),
        }
        self.window_picker_active = True
        self.window_picker_candidate = None
        self.window_picker_last_invalid_reason = None
        self.diagnostics.record("WINDOW_PICKER_START", reason_code="OK")

        try:
            self.window_picker_highlight = WindowPickerHighlight(self.root)
            # Full Menuと既存Capture Frameが候補を塞がないよう一時的に退避する。
            self._hide_app_windows("WINDOW_PICKER")
            self.window_picker_hook = WindowPickerHook(self._post_window_picker_event)
            self.window_picker_hook.start()
            self.window_picker_hook.ready_event.wait(0.25)
            if not self.window_picker_hook.ready:
                self._finish_window_picker(False, "HOOK_INSTALL_FAILED")
                return
            self._window_picker_show_candidate(None)
            self._reset_auto_hide_timer("WINDOW_PICKER_START")
        except Exception:
            self.diagnostics.record("WINDOW_PICKER_INVALID_TARGET", reason_code="PICKER_START_FAILED")
            self._finish_window_picker(False, "PICKER_START_FAILED")

    def _handle_window_picker_event(self, event_name, x, y):
        if not self.window_picker_active:
            return
        if event_name == "escape":
            self._finish_window_picker(False, "ESCAPE")
            return
        if event_name == "right_click":
            # picker中の右クリックは通常のglobal right-click表示切替へ流さない。
            self._finish_window_picker(False, "RIGHT_CLICK")
            return
        if event_name == "move":
            candidate = self._window_picker_resolve(x, y)
            if candidate.get("valid"):
                signature = (
                    candidate.get("x"), candidate.get("y"), candidate.get("width"),
                    candidate.get("height"), candidate.get("classification"),
                    candidate.get("source"),
                )
                previous = self.window_picker_candidate or {}
                previous_signature = (
                    previous.get("x"), previous.get("y"), previous.get("width"),
                    previous.get("height"), previous.get("classification"),
                    previous.get("source"),
                )
                self.window_picker_candidate = candidate
                self.window_picker_last_invalid_reason = None
                if signature != previous_signature:
                    self.diagnostics.record(
                        "WINDOW_PICKER_CANDIDATE",
                        x=candidate["x"], y=candidate["y"],
                        width=candidate["width"], height=candidate["height"],
                        target_classification=candidate.get("classification", "TOP_LEVEL"),
                        rect_source=candidate.get("source", "UNKNOWN"),
                        reason_code="OK",
                    )
                self._window_picker_show_candidate(candidate)
            else:
                self.window_picker_candidate = None
                self._window_picker_record_invalid(candidate.get("reason"))
                self._window_picker_show_candidate(None)
            return
        if event_name == "left_click":
            candidate = self._window_picker_resolve(x, y)
            if not candidate.get("valid"):
                self.window_picker_candidate = None
                self._window_picker_record_invalid(candidate.get("reason"))
                self._window_picker_show_candidate(None)
                return
            self.capture_frame.set_bounds(
                candidate["x"], candidate["y"],
                candidate["width"], candidate["height"],
            )
            self.diagnostics.record(
                "WINDOW_PICKER_CONFIRM",
                x=candidate["x"], y=candidate["y"],
                width=candidate["width"], height=candidate["height"],
                target_classification=candidate.get("classification", "TOP_LEVEL"),
                rect_source=candidate.get("source", "UNKNOWN"),
                reason_code="OK",
            )
            self._finish_window_picker(True, "CONFIRM")

    def _finish_window_picker(self, success, reason):
        """pickerを終了し、開始前の表示状態だけを復元する。presetは自動保存しない。"""
        if not self.window_picker_active and not self.window_picker_prior_state:
            return
        hook = self.window_picker_hook
        self.window_picker_hook = None
        self.window_picker_active = False
        self.window_picker_candidate = None
        if hook:
            try:
                hook.stop()
            except Exception:
                pass
        highlight = self.window_picker_highlight
        self.window_picker_highlight = None
        if highlight:
            try:
                highlight.destroy()
            except Exception:
                pass

        prior = self.window_picker_prior_state or {}
        self.window_picker_prior_state = None
        if not success and prior.get("geometry"):
            try:
                self.capture_frame.set_bounds(*prior["geometry"])
            except Exception:
                pass
        try:
            if prior.get("root_visible", False):
                self.root.deiconify()
                self.root.lift()
            else:
                iconify = getattr(self.root, "iconify", None)
                if callable(iconify):
                    iconify()
                else:
                    state = getattr(self.root, "state", None)
                    if callable(state):
                        state("iconic")
        except Exception:
            pass
        try:
            if prior.get("frame_visible", False):
                self._show_frame_internal("WINDOW_PICKER_RESTORE")
            else:
                self._hide_frame_internal("WINDOW_PICKER_RESTORE")
        except Exception:
            pass
        if not success:
            self.diagnostics.record("WINDOW_PICKER_CANCEL", reason_code=str(reason or "CANCEL"))
        # right button up from the picker must not immediately toggle the normal UI.
        if reason == "RIGHT_CLICK":
            self.window_picker_just_cancelled_until = time.time() + 0.5
        self._reset_auto_hide_timer("WINDOW_PICKER_END")

    def _schedule_auto_hide_loop(self):
        self._check_auto_hide_timer_loop()

    def _is_pointer_over_window(self, win, px=None, py=None):
        """指定したウィンドウ（タイトルバー等の装飾を含む全体）にポインタがあるか判定。"""
        if not win or not win.winfo_exists():
            return False
        try:
            if not win.winfo_viewable():
                return False
        except Exception:
            return False

        if px is None or py is None:
            try:
                px, py = self.root.winfo_pointerxy()
            except Exception:
                try:
                    pt = wintypes.POINT()
                    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
                    px, py = pt.x, pt.y
                except Exception:
                    return False

        # 1. Win32 GetWindowRect でタイトルバー・外枠を含む矩形を判定
        try:
            hwnd = int(win.wm_frame(), 16)
            if hwnd:
                rect = wintypes.RECT()
                if ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return rect.left <= px < rect.right and rect.top <= py < rect.bottom
        except Exception:
            pass

        # 2. フォールバック: Tkinter の client geometry による判定
        try:
            rx = win.winfo_rootx()
            ry = win.winfo_rooty()
            rw = win.winfo_width()
            rh = win.winfo_height()
            return rx <= px < rx + rw and ry <= py < ry + rh
        except Exception:
            return False

    def _is_pointer_over_screenshot_tool(self, px=None, py=None) -> bool:
        """Full Menu または Capture Frame（中央透明部を含む四角形全体）にポインタがあるか判定。"""
        if px is None or py is None:
            try:
                px, py = self.root.winfo_pointerxy()
            except Exception:
                try:
                    pt = wintypes.POINT()
                    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
                    px, py = pt.x, pt.y
                except Exception:
                    return False

        # 1. Full Menu（タイトルバーや子Widgetを含む全体）
        if self._is_pointer_over_window(self.root, px, py):
            return True

        # 2. その他自前のToplevelウィンドウ（設定ダイアログ、履歴ダイアログ等）
        try:
            for child in self.root.winfo_children():
                if isinstance(child, tk.Toplevel) and child != self.capture_frame:
                    if self._is_pointer_over_window(child, px, py):
                        return True
        except Exception:
            pass

        # 3. Capture Frame 矩形全体（中央透明部、Resize Edge, Corner, Move Band, 各種ボタン含む）
        try:
            if self.frame_visible and self.capture_frame.winfo_viewable():
                fx = self.capture_frame.curr_x
                fy = self.capture_frame.curr_y
                fw = self.capture_frame.curr_w
                fh = self.capture_frame.curr_h
                if fx <= px < fx + fw and fy <= py < fy + fh:
                    return True
        except Exception:
            pass

        return False

    def _check_auto_hide_timer_loop(self):
        # マウス移動での勝手な再表示は一切行わない
        # 自動非表示ON時はFull Menuと撮影枠を必ず同じタイミングで非表示にする
        if getattr(self, "window_picker_active", False):
            self.auto_hide_loop_id = self.root.after(200, self._check_auto_hide_timer_loop)
            return
        try:
            menu_visible = bool(self.root.winfo_viewable())
        except Exception:
            menu_visible = False
        windows_visible = self.frame_visible or menu_visible
        if self.auto_hide_enabled_var.get() and windows_visible and not self.is_counting_down:
            user_is_working = (
                self.capture_frame.drag_mode is not None
                or self._is_pointer_over_screenshot_tool()
            )
            if user_is_working:
                # ユーザーが操作中、またはFull Menu / Capture Frame内にカーソルがある間はタイマーを常にリセット（消さない）
                if getattr(self, "auto_hide_is_counting", False):
                    self.auto_hide_is_counting = False
                    if self.trouble_recorder:
                        self.trouble_recorder.record_event("countdown_cancelled", reason="user_working")
                self.last_activity_time = time.time()
            else:
                elapsed = time.time() - self.last_activity_time
                sec = self.auto_hide_seconds_var.get()
                if not getattr(self, "auto_hide_is_counting", False):
                    self.auto_hide_is_counting = True
                    if self.trouble_recorder:
                        self.trouble_recorder.record_event("countdown_started", elapsed=f"{elapsed:.2f}s", threshold=f"{sec}s")
                if elapsed >= sec:
                    self.diagnostics.increment("timer_fire_count")
                    self.diagnostics.record(
                        "AUTOHIDE_TIMER_FIRE", generation=self.auto_hide_generation,
                        timeout_ms=int(sec) * 1000, valid=True, reason_code="OK",
                    )
                    if self.trouble_recorder:
                        self.trouble_recorder.record_event("countdown_timeout", elapsed=f"{elapsed:.2f}s", threshold=f"{sec}s")
                    self.auto_hide_is_counting = False
                    self._hide_app_windows("AUTOHIDE")

        self.auto_hide_loop_id = self.root.after(200, self._check_auto_hide_timer_loop)

    # --- 撮影フロー（共通保存先を使用） ---
    @staticmethod
    def _supports_capture_exclusion():
        """WDA_EXCLUDEFROMCAPTUREを正式サポートするWindows 10 2004以降か判定する。"""
        try:
            version = sys.getwindowsversion()
            return os.name == "nt" and version.major >= 10 and version.build >= 19041
        except Exception:
            return False

    def _own_top_level_windows(self):
        windows = [self.root, self.capture_frame]
        try:
            for child in self.root.winfo_children():
                if isinstance(child, tk.Toplevel) and child not in windows:
                    windows.append(child)
        except Exception:
            pass
        return windows

    def _diagnostic_window_role(self, window):
        if window is self.root:
            return "MAIN_CONTROL"
        if window is self.capture_frame:
            return "CAPTURE_FRAME"
        return "SELF_DIALOG"

    def _set_window_capture_exclusion(self, window):
        """自アプリのトップレベルHWNDだけを画面キャプチャ対象外にする。"""
        role = self._diagnostic_window_role(window)
        self.diagnostics.increment("wda_apply_attempt_count")
        if not self._supports_capture_exclusion():
            self.diagnostics.record("WDA_APPLY", role=role, success=False, requested_affinity=0x11, reason_code="WDA_UNSUPPORTED")
            return False
        try:
            user32 = ctypes.windll.user32
            hwnd = int(window.winfo_id())

            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user32.GetAncestor.restype = wintypes.HWND
            top_hwnd = user32.GetAncestor(hwnd, 2)  # GA_ROOT
            if top_hwnd:
                hwnd = top_hwnd
            try:
                visible = bool(window.winfo_viewable())
            except Exception:
                visible = False
            self.diagnostics.record_hwnd(role, hwnd, visible)

            user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
            user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
            ctypes.set_last_error(0)
            if not user32.SetWindowDisplayAffinity(hwnd, 0x00000011):  # WDA_EXCLUDEFROMCAPTURE
                self.diagnostics.record(
                    "WDA_SET", role=role, hwnd=hwnd, success=False,
                    requested_affinity=0x11, last_error=ctypes.get_last_error(), reason_code="WDA_SET_FAILED",
                )
                return False
            self.diagnostics.increment("wda_set_success_count")
            self.diagnostics.record("WDA_SET", role=role, hwnd=hwnd, success=True, requested_affinity=0x11, reason_code="OK")

            affinity = wintypes.DWORD()
            user32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            user32.GetWindowDisplayAffinity.restype = wintypes.BOOL
            if not user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(affinity)):
                self.diagnostics.record(
                    "WDA_GET", role=role, hwnd=hwnd, success=False,
                    requested_affinity=0x11, last_error=ctypes.get_last_error(), reason_code="WDA_GET_FAILED",
                )
                return False
            self.diagnostics.increment("wda_get_success_count")
            matched = affinity.value == 0x00000011
            if matched:
                self.diagnostics.increment("wda_effective_match_count")
            self.diagnostics.record(
                "WDA_GET", role=role, hwnd=hwnd, success=True,
                requested_affinity=0x11, effective_affinity=int(affinity.value),
                reason_code="OK" if matched else "WDA_EFFECTIVE_MISMATCH",
            )
            return matched
        except Exception as exc:
            self.diagnostics.record("WDA_APPLY", role=role, success=False, exception_type=type(exc).__name__, reason_code="WDA_EXCEPTION")
            return False

    def _refresh_capture_exclusion(self):
        """各自前ウィンドウへWDAを適用し、個別の成功状態を返す。"""
        self.diagnostics.increment("wda_refresh_count")
        self.diagnostics.record("WDA_REFRESH", count=len(self._own_top_level_windows()), reason_code="OK")
        status = {}
        for window in self._own_top_level_windows():
            status[window] = self._set_window_capture_exclusion(window)
        self.capture_affinity_status = status
        return status

    @staticmethod
    def _rectangles_intersect(ax, ay, aw, ah, bx, by, bw, bh):
        return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah

    def _window_intersects_capture(self, window, x, y, w, h):
        """表示中の自前ウィンドウが撮影矩形と重なるかを判定する。"""
        try:
            if not window.winfo_viewable():
                return False
            wx = window.winfo_rootx()
            wy = window.winfo_rooty()
            ww = window.winfo_width()
            wh = window.winfo_height()
            return self._rectangles_intersect(x, y, w, h, wx, wy, ww, wh)
        except Exception:
            # 判定できない自前ウィンドウは、写り込み防止を優先して退避する。
            return True

    def _show_file_in_explorer(self, file_path):
        """同じ保存先のExplorerを再利用し、撮影ファイルを選択する。"""
        try:
            normalized_path = os.path.normpath(os.path.abspath(file_path))
            escaped_path = normalized_path.replace("'", "''")
            script = rf"""
$target = [IO.Path]::GetFullPath('{escaped_path}')
$folder = [IO.Path]::GetDirectoryName($target)
$mutex = [Threading.Mutex]::new($false, 'Local\ScreenshotPresetExplorerReveal')
$locked = $false
$foundExisting = $false
$startedExplorer = $false

try {{
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class ScreenshotPresetExplorerForeground {{
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool ShowWindowAsync(IntPtr hWnd, int nCmdShow);
}}
'@ -ErrorAction Stop
}} catch {{}}

function Find-TargetExplorerWindow($shell, $targetFolder) {{
    foreach ($window in @($shell.Windows())) {{
        try {{
            $openFolder = [IO.Path]::GetFullPath([string]$window.Document.Folder.Self.Path).TrimEnd('\')
            if ([string]::Equals($openFolder, $targetFolder.TrimEnd('\'), [StringComparison]::OrdinalIgnoreCase)) {{
                return $window
            }}
        }} catch {{}}
    }}
    return $null
}}

function Select-TargetFile($window, $targetFile) {{
    try {{
        $item = $window.Document.Folder.ParseName([IO.Path]::GetFileName($targetFile))
        if ($null -eq $item) {{ return $false }}
        # SELECT | DESELECTOTHERS | ENSUREVISIBLE | FOCUSED
        $window.Document.SelectItem($item, 29)
        $window.Visible = $true
        try {{
            $hwnd = [IntPtr]([long]$window.HWND)
            [void][ScreenshotPresetExplorerForeground]::ShowWindowAsync($hwnd, 9)
            [void][ScreenshotPresetExplorerForeground]::SetForegroundWindow($hwnd)
        }} catch {{}}
        return $true
    }} catch {{
        return $false
    }}
}}

try {{
    $locked = $mutex.WaitOne(5000)
    if (-not $locked) {{ throw 'Explorer selection mutex timeout' }}
    $shell = New-Object -ComObject Shell.Application
    $window = Find-TargetExplorerWindow $shell $folder

    if ($null -ne $window) {{
        $foundExisting = $true
        if (Select-TargetFile $window $target) {{ exit 0 }}
        try {{ $window.Refresh() }} catch {{}}
        Start-Sleep -Milliseconds 100
        if (Select-TargetFile $window $target) {{ exit 0 }}
        # 既存ウィンドウがある場合は、選択に失敗しても新しいExplorerを増やさない。
        exit 1
    }}

    Start-Process -FilePath explorer.exe -ArgumentList ('/select,"' + $target + '"')
    $startedExplorer = $true

    # 起動直後の次要求が別ウィンドウを増やさないよう、Shell登録まで待って選択を確定する。
    for ($i = 0; $i -lt 30; $i++) {{
        Start-Sleep -Milliseconds 100
        $window = Find-TargetExplorerWindow $shell $folder
        if ($null -ne $window) {{
            [void](Select-TargetFile $window $target)
            break
        }}
    }}
    exit 0
}} catch {{
    if (-not $foundExisting -and -not $startedExplorer) {{
        try {{ Start-Process -FilePath explorer.exe -ArgumentList ('/select,"' + $target + '"') }} catch {{}}
    }}
    exit 1
}} finally {{
    if ($locked) {{ try {{ $mutex.ReleaseMutex() }} catch {{}} }}
    $mutex.Dispose()
}}
"""
            encoded_script = base64.b64encode(script.encode("utf-16le")).decode("ascii")
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded_script],
                creationflags=creation_flags,
            )
            return True
        except Exception as e:
            # PowerShell自体を開始できない場合だけ、従来のWindows標準呼び出しへ戻す。
            try:
                subprocess.Popen(["explorer.exe", f"/select,{normalized_path}"])
                return True
            except Exception as fallback_error:
                self.lbl_result.config(
                    text=f"保存成功（Explorer表示失敗: {fallback_error}）",
                    foreground="#B36B00"
                )
                return False

    @staticmethod
    def _normalize_capture_trigger(trigger):
        value = str(trigger or "OTHER").upper()
        return value if value in CAPTURE_TRIGGER_VALUES else "OTHER"

    def _capture_queue(self):
        queue = getattr(self, "pending_capture_requests", None)
        if queue is None:
            queue = deque()
            self.pending_capture_requests = queue
        return queue

    def _capture_queue_limit(self):
        try:
            return max(1, int(getattr(self, "pending_capture_queue_limit", CAPTURE_PENDING_LIMIT)))
        except (TypeError, ValueError):
            return CAPTURE_PENDING_LIMIT

    def _set_capture_status(self, text, foreground="#996600"):
        try:
            self.lbl_result.config(text=text, foreground=foreground)
        except Exception:
            pass

    def _enqueue_capture_request(self, trigger, mode="IMMEDIATE", delay_seconds=0):
        """撮影中の要求を上限付きで保持する。無制限キューは作らない。"""
        queue = self._capture_queue()
        limit = self._capture_queue_limit()
        depth = len(queue)
        if depth >= limit:
            self.diagnostics.increment("capture_queue_full_rejected_count")
            self.diagnostics.record(
                "CAPTURE_REQUEST_QUEUE_FULL", trigger=trigger, count=depth,
                reason_code="QUEUE_FULL",
            )
            self._set_capture_status("撮影要求が多すぎるため、一部を受け付けませんでした")
            return False

        queue.append({
            "trigger": self._normalize_capture_trigger(trigger),
            "mode": "DELAY" if mode == "DELAY" else "IMMEDIATE",
            "delay_seconds": max(0, int(delay_seconds or 0)),
        })
        depth = len(queue)
        self.diagnostics.increment("capture_request_accepted_count")
        self.diagnostics.increment("capture_request_queued_count")
        self.diagnostics.record(
            "CAPTURE_REQUEST_ACCEPTED", trigger=trigger, count=depth,
            reason_code="QUEUED",
        )
        self.diagnostics.record(
            "CAPTURE_REQUEST_QUEUED", trigger=trigger, count=depth,
            reason_code="CAPTURING",
        )
        return True

    def _invoke_capture_request(self, trigger):
        """共通撮影処理をGUIスレッドで1回呼ぶ。旧テストの差替えも許容する。"""
        if getattr(self, "_capture_shutdown", False):
            self.diagnostics.record(
                "CAPTURE_REQUEST_REJECTED", trigger=trigger, reason_code="SHUTDOWN",
            )
            return False
        self._active_capture_trigger = self._normalize_capture_trigger(trigger)
        try:
            # 引数なしで呼ぶことで、既存の分離テストが差し替える
            # _execute_capture() も同じ共通経路で扱える。
            self._execute_capture()
            return True
        except Exception as exc:
            # 実装側の例外漏れがあっても、次の要求を永久に止めない。
            self.is_capturing = False
            self.diagnostics.increment("capture_request_failed_count")
            self.diagnostics.record(
                "CAPTURE_FAILED", trigger=self._active_capture_trigger,
                exception_type=type(exc).__name__, reason_code="CAPTURE_EXCEPTION",
            )
            self._set_capture_status("撮影に失敗しました", "#CC0000")
            return False
        finally:
            self._active_capture_trigger = None

    def _request_capture(self, trigger="OTHER"):
        """撮影要求を受理し、実行中なら直列化キューへ積む。"""
        trigger = self._normalize_capture_trigger(trigger)
        if getattr(self, "_capture_shutdown", False):
            self.diagnostics.record(
                "CAPTURE_REQUEST_REJECTED", trigger=trigger, reason_code="SHUTDOWN",
            )
            return False
        if getattr(self, "is_capturing", False):
            return self._enqueue_capture_request(trigger)

        self.diagnostics.increment("capture_request_accepted_count")
        self.diagnostics.record(
            "CAPTURE_REQUEST_ACCEPTED", trigger=trigger, count=0,
            reason_code="READY",
        )
        return self._invoke_capture_request(trigger)

    def _drain_pending_capture_requests(self):
        """待機キューを1件ずつ処理する。撮影は同時に2本走らせない。"""
        if getattr(self, "_pending_capture_drain_active", False):
            return
        if getattr(self, "_capture_shutdown", False):
            queue = self._capture_queue()
            if queue:
                discarded = len(queue)
                queue.clear()
                self.diagnostics.record(
                    "CAPTURE_QUEUE_DISCARDED", count=discarded,
                    reason_code="SHUTDOWN",
                )
            return

        self._pending_capture_drain_active = True
        try:
            queue = self._capture_queue()
            while queue and not getattr(self, "is_capturing", False):
                request = queue.popleft()
                trigger = self._normalize_capture_trigger(request.get("trigger"))
                if request.get("mode") == "DELAY" and request.get("delay_seconds", 0) > 0:
                    self.diagnostics.record(
                        "CAPTURE_REQUEST_DEQUEUED", trigger=trigger, count=len(queue),
                        reason_code="START_DELAY",
                    )
                    self._start_countdown(int(request["delay_seconds"]))
                    break
                self.diagnostics.record(
                    "CAPTURE_REQUEST_DEQUEUED", trigger=trigger, count=len(queue),
                    reason_code="START_CAPTURE",
                )
                self._invoke_capture_request(trigger)
        finally:
            self._pending_capture_drain_active = False

    @staticmethod
    def _allocate_capture_path(save_folder, now=None):
        """読みやすい時刻名を保ちつつ、同一時刻の既存JPEGを上書きしない。"""
        now = now or datetime.datetime.now()
        base_name = now.strftime("%Y-%m-%d_%H-%M-%S") + f"-{now.microsecond // 1000:03d}"
        file_path = os.path.join(save_folder, f"{base_name}.jpg")
        counter = 1
        while os.path.exists(file_path):
            file_path = os.path.join(save_folder, f"{base_name}_{counter}.jpg")
            counter += 1
        return file_path

    def start_capture_flow(self, force_if_countdown=False, trigger="OTHER"):
        trigger = self._normalize_capture_trigger(trigger)
        self.last_activity_time = time.time()
        if getattr(self, "_capture_shutdown", False):
            self.diagnostics.record(
                "CAPTURE_REQUEST_REJECTED", trigger=trigger, reason_code="SHUTDOWN",
            )
            return False
        if self.is_counting_down:
            if force_if_countdown:
                return self._force_capture_from_countdown(trigger)
            return False

        try:
            delay = int(self.delay_seconds_var.get())
        except (TypeError, ValueError):
            delay = 0
        if delay <= 0:
            return self._request_capture(trigger)

        if getattr(self, "is_capturing", False):
            return self._enqueue_capture_request(trigger, mode="DELAY", delay_seconds=delay)

        self.diagnostics.increment("capture_request_accepted_count")
        self.diagnostics.record(
            "CAPTURE_REQUEST_ACCEPTED", trigger=trigger, count=0,
            reason_code="DELAY_START",
        )
        self._start_countdown(delay)
        return True

    def _start_countdown(self, seconds):
        self.countdown_generation += 1
        generation = self.countdown_generation
        self.is_counting_down = True
        self.countdown_committed_generation = None
        self.countdown_remaining = int(seconds)
        self.last_activity_time = time.time()
        self.diagnostics.record(
            "DELAY_COUNTDOWN_START", delay_seconds=int(seconds),
            remaining_seconds=int(seconds), generation=generation, reason_code="OK",
        )

        self._show_frame_internal()

        self.btn_capture.config(state=tk.NORMAL, text="📸 撮影 (Alt + S)")
        self._countdown_tick(generation)

    def _countdown_tick(self, generation=None):
        if generation is None:
            generation = self.countdown_generation
        if not self.is_counting_down or generation != self.countdown_generation:
            self.diagnostics.record(
                "DELAY_STALE_TIMER_IGNORED", generation=generation,
                remaining_seconds=max(0, int(getattr(self, "countdown_remaining", 0))),
                reason_code="STALE_TIMER",
            )
            return

        if self.countdown_remaining > 0:
            self.diagnostics.record(
                "DELAY_COUNTDOWN_TICK", generation=generation,
                delay_seconds=int(self.delay_seconds_var.get()),
                remaining_seconds=int(self.countdown_remaining), reason_code="OK",
            )
            msg = f"撮影まで: {self.countdown_remaining} 秒..."
            self.lbl_result.config(text=msg, foreground="#D9534F")
            self.capture_frame.set_countdown(f"📸 {self.countdown_remaining} 秒後に自動撮影")
            self.countdown_remaining -= 1
            self.countdown_after_id = self.root.after(
                1000, lambda current_generation=generation: self._countdown_tick(current_generation)
            )
        else:
            self.countdown_after_id = None
            self._commit_delayed_capture(generation, forced=False, trigger="TIMER")

    def _cancel_countdown_timer(self, generation, reason_code):
        after_id = self.countdown_after_id
        self.countdown_after_id = None
        if after_id is not None:
            try:
                self.root.after_cancel(after_id)
            except Exception:
                pass
        self.diagnostics.record(
            "DELAY_TIMER_CANCELLED", generation=generation,
            remaining_seconds=max(0, int(self.countdown_remaining)),
            reason_code=reason_code,
        )

    def _force_capture_from_countdown(self, trigger):
        generation = self.countdown_generation
        self.diagnostics.record(
            "DELAY_FORCE_CAPTURE_REQUEST", generation=generation,
            delay_seconds=int(self.delay_seconds_var.get()),
            remaining_seconds=max(0, int(self.countdown_remaining)),
            trigger=trigger, reason_code="USER_REPRESS",
        )
        self._cancel_countdown_timer(generation, "USER_REPRESS")
        self._commit_delayed_capture(generation, forced=True, trigger=trigger)

    def _commit_delayed_capture(self, generation, forced, trigger="OTHER"):
        if (
            not self.is_counting_down
            or generation != self.countdown_generation
            or self.countdown_committed_generation == generation
        ):
            self.diagnostics.record(
                "DELAY_STALE_TIMER_IGNORED", generation=generation,
                remaining_seconds=max(0, int(self.countdown_remaining)),
                reason_code="ALREADY_COMMITTED",
            )
            return False
        self.countdown_committed_generation = generation
        self.is_counting_down = False
        self.countdown_after_id = None
        self.countdown_remaining = 0
        self.capture_frame.set_countdown(None)
        self.btn_capture.config(state=tk.NORMAL, text="📸 撮影 (Alt + S)")
        self.diagnostics.record(
            "DELAY_CAPTURE_EXECUTED", generation=generation,
            remaining_seconds=0, trigger=trigger,
            reason_code="FORCED" if forced else "TIMER_ELAPSED",
        )
        self._request_capture(trigger)
        return True

    def _execute_capture(self):
        if self.is_capturing:
            return
        capture_trigger = self._normalize_capture_trigger(
            getattr(self, "_active_capture_trigger", None)
        )
        capture_id = self.diagnostics.next_capture_id()
        capture_started = time.monotonic()
        capture_result = False
        capture_width = 0
        capture_height = 0
        capture_error = None
        capture_failed_recorded = False
        self.diagnostics.increment("capture_request_count")
        self.diagnostics.increment("capture_request_started_count")
        self.diagnostics.record(
            "CAPTURE_STARTED", capture_id=capture_id, trigger=capture_trigger,
            count=len(self._capture_queue()), reason_code="OK",
        )
        self.is_capturing = True
        self.is_counting_down = False
        try:
            self.btn_capture.config(state=tk.NORMAL)
        except Exception:
            pass

        try:
            save_folder = self.common_save_folder
            if not save_folder:
                save_folder = DEFAULT_CAPTURE_DIR

            os.makedirs(save_folder, exist_ok=True)

            file_path = self._allocate_capture_path(save_folder)

            x, y, w, h = self.capture_frame.get_capture_rect()
            capture_width, capture_height = int(w), int(h)
            self.diagnostics.record(
                "CAPTURE_REQUEST", capture_id=capture_id, backend="GDI_BITBLT",
                width=w, height=h, trigger=capture_trigger, reason_code="OK",
            )
            if self.trouble_recorder:
                self.trouble_recorder.record_event("capture_begin", bounds=f"{x},{y},{w}x{h}")

            # 撮影前に表示中だったウィンドウ状態を正確に記録
            was_frame_visible = self.frame_visible and bool(self.capture_frame.winfo_viewable())
            was_root_visible = bool(self.root.winfo_viewable())

            # 1. WDAは補助防御として維持する。ただしGDI BitBltでは除外領域が黒くなるため、
            # 撮影矩形と重なる表示中の自前top-level UIはWDA成否に関係なく退避する。
            affinity_status = self._refresh_capture_exclusion()
            windows_to_hide = []
            own_windows = self._own_top_level_windows()
            overlap_count = sum(
                1 for window in own_windows
                if self._window_intersects_capture(window, x, y, w, h)
            )
            self.diagnostics.record(
                "SELF_UI_OVERLAP", capture_id=capture_id,
                self_overlap_count=overlap_count,
                wda_applied_count=sum(1 for value in affinity_status.values() if value),
                reason_code="OK",
            )
            if (
                was_frame_visible
                and self._window_intersects_capture(self.capture_frame, x, y, w, h)
            ):
                windows_to_hide.append(self.capture_frame)
            if (
                was_root_visible
                and self._window_intersects_capture(self.root, x, y, w, h)
            ):
                windows_to_hide.append(self.root)
            for child in self.root.winfo_children():
                if isinstance(child, tk.Toplevel) and child != self.capture_frame:
                    if (
                        self._window_intersects_capture(child, x, y, w, h)
                    ):
                        windows_to_hide.append(child)
            self.diagnostics.record(
                "TEMP_HIDE_START", capture_id=capture_id,
                temp_hide_count=len(windows_to_hide), temp_hide_used=bool(windows_to_hide),
                fallback_used=bool(windows_to_hide), wait_ms=80 if windows_to_hide else 0,
                reason_code="SELF_UI_OVERLAP" if windows_to_hide else "OK",
            )
            hidden_windows = []
            try:
                for window in windows_to_hide:
                    try:
                        window.withdraw()
                        hidden_windows.append(window)
                    except Exception:
                        pass
                if hidden_windows:
                    self.diagnostics.increment("temporary_hide_count", len(hidden_windows))
                    self.root.update_idletasks()
                    self.root.update()
                    time.sleep(0.08)
                self.diagnostics.record(
                    "TEMP_HIDE_END", capture_id=capture_id,
                    temp_hide_count=len(hidden_windows), temp_hide_used=bool(hidden_windows),
                    wait_ms=80 if hidden_windows else 0,
                    success=len(hidden_windows) == len(windows_to_hide),
                    reason_code="OK" if len(hidden_windows) == len(windows_to_hide) else "TEMP_HIDE_FAILED",
                )
                bitblt_started = time.monotonic()
                self.diagnostics.record("BITBLT_START", capture_id=capture_id, backend="GDI_BITBLT", width=w, height=h, reason_code="OK")
                try:
                    self.capturer.capture_rect_to_jpeg(x, y, w, h, file_path, quality=self.jpeg_quality)
                except Exception as e:
                    capture_error = e
                    self.diagnostics.increment("bitblt_failure_count")
                    self.diagnostics.record(
                        "BITBLT_END", capture_id=capture_id, success=False,
                        duration_ms=round((time.monotonic() - bitblt_started) * 1000, 3),
                        exception_type=type(e).__name__, reason_code="BITBLT_FAILED",
                    )
                else:
                    self.diagnostics.increment("bitblt_success_count")
                    self.diagnostics.record(
                        "BITBLT_END", capture_id=capture_id, success=True,
                        duration_ms=round((time.monotonic() - bitblt_started) * 1000, 3),
                        result_width=w, result_height=h, reason_code="OK",
                    )
            finally:
                restore_failures = 0
                self.diagnostics.record("TEMP_RESTORE_START", capture_id=capture_id, count=len(hidden_windows), reason_code="OK")
                for win in hidden_windows:
                    try:
                        win.deiconify()
                    except Exception:
                        restore_failures += 1
                if restore_failures:
                    self.diagnostics.increment("restore_failure_count", restore_failures)
                self.diagnostics.record(
                    "TEMP_RESTORE_END", capture_id=capture_id,
                    restore_failure_count=restore_failures,
                    success=restore_failures == 0,
                    reason_code="OK" if restore_failures == 0 else "RESTORE_FAILED",
                )

            self.root.update_idletasks()
            self.root.update()

            # 6. 成功時だけ撮影枠を約0.1秒白くして、軽いシャッター感を示す。
            if not capture_error and was_frame_visible:
                self.capture_frame.flash_shutter()
                self.root.after(100, self.capture_frame.restore_border_color)
            elif was_frame_visible:
                self.capture_frame.restore_border_color()

            self.last_activity_time = time.time()
            self.last_capture_time = time.time()

            if self.trouble_recorder:
                self.trouble_recorder.record_event("capture_end", success=not bool(capture_error))

            if capture_error:
                self.diagnostics.increment("capture_request_failed_count")
                self.diagnostics.record(
                    "CAPTURE_FAILED", capture_id=capture_id, trigger=capture_trigger,
                    exception_type=type(capture_error).__name__, reason_code="CAPTURE_FAILED",
                )
                capture_failed_recorded = True
                try:
                    self.lbl_result.config(text=f"撮影失敗: {capture_error}", foreground="#CC0000")
                except Exception:
                    pass
                try:
                    messagebox.showerror("撮影エラー", f"スクリーンショットの保存に失敗しました:\n{capture_error}")
                except Exception:
                    pass
            else:
                capture_result = True
                self.diagnostics.increment("capture_request_completed_count")
                self.diagnostics.record(
                    "CAPTURE_COMPLETED", capture_id=capture_id, trigger=capture_trigger,
                    count=len(self._capture_queue()), reason_code="OK",
                )
                rel_or_name = os.path.basename(file_path)
                self.lbl_result.config(text=f"保存成功: {rel_or_name} ({w}x{h})", foreground="#008800")
                if self.show_in_explorer_var.get():
                    self.root.after(0, lambda path=file_path: self._show_file_in_explorer(path))
        except Exception as exc:
            # 予約先の生成、UI更新、Explorer連携などの想定外例外でも
            # 下のfinallyで状態を戻し、次の要求を受けられるようにする。
            capture_error = exc
            if not capture_failed_recorded:
                self.diagnostics.increment("capture_request_failed_count")
                self.diagnostics.record(
                    "CAPTURE_FAILED", capture_id=capture_id, trigger=capture_trigger,
                    exception_type=type(exc).__name__, reason_code="CAPTURE_EXCEPTION",
                )
                capture_failed_recorded = True
            try:
                self.lbl_result.config(text="撮影に失敗しました", foreground="#CC0000")
            except Exception:
                pass
            raise
        finally:
            self.diagnostics.record(
                "CAPTURE_END", capture_id=capture_id, success=capture_result,
                duration_ms=round((time.monotonic() - capture_started) * 1000, 3),
                result_width=capture_width if capture_result else 0,
                result_height=capture_height if capture_result else 0,
                reason_code="OK" if capture_result else "CAPTURE_FAILED",
            )
            self.is_capturing = False
            if not getattr(self, "_capture_shutdown", False):
                self._drain_pending_capture_requests()

    # --- 状態の保存と復元 ---
    def _load_app_state(self):
        if not os.path.exists(APP_STATE_FILE):
            return
        try:
            with open(APP_STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)

            x = state.get("frame_x", 100)
            y = state.get("frame_y", 100)
            w = state.get("frame_w", 640)
            h = state.get("frame_h", 480)
            self.capture_frame.set_bounds(x, y, w, h)

            self._show_frame_internal()

            loaded_save_folder = state.get("common_save_folder") or state.get("save_folder")
            if loaded_save_folder:
                self.common_save_folder = os.path.normpath(loaded_save_folder)
            else:
                self.common_save_folder = DEFAULT_CAPTURE_DIR
            self.lbl_save_folder_path.config(text=self.common_save_folder)

            last_id = state.get("last_preset_id")
            if last_id:
                for idx, p in enumerate(self.displayed_presets):
                    if p.get("id") == last_id:
                        self.preset_listbox.selection_clear(0, tk.END)
                        self.preset_listbox.selection_set(idx)
                        self.preset_listbox.activate(idx)
                        self.selection_anchor_index = idx
                        self.selected_preset_ids = {last_id}
                        self._apply_preset_by_index(idx)
                        self._update_selection_display()
                        break

            self.delay_seconds_var.set(state.get("delay_seconds", 0))
            self.auto_hide_enabled_var.set(bool(state.get("auto_hide_enabled", False)))
            try:
                saved_auto_hide_seconds = int(state.get("auto_hide_seconds", 5))
            except (TypeError, ValueError):
                saved_auto_hide_seconds = 5
            if saved_auto_hide_seconds not in (1, 2, 3, 5, 10, 30, 60):
                saved_auto_hide_seconds = 5
            self.auto_hide_seconds_var.set(saved_auto_hide_seconds)
            self._update_auto_hide_btn_appearance()
            self.jpeg_quality = state.get("jpeg_quality", 95)
            self.show_in_explorer_var.set(state.get("show_in_explorer", False))

            saved_opacity = state.get("frame_opacity", 100)
            try:
                saved_opacity = max(15, min(100, int(saved_opacity)))
            except Exception:
                saved_opacity = 100
            self.frame_opacity_var.set(saved_opacity)
            if hasattr(self, "lbl_opacity_val"):
                self.lbl_opacity_val.config(text=f"{saved_opacity}%")
            self.capture_frame.set_opacity(saved_opacity)

            self.last_activity_time = time.time()
        except Exception as e:
            print(f"状態復元エラー: {e}")

    def _save_app_state(self):
        state = {
            "last_preset_id": self.selected_preset_id,
            "frame_x": self.capture_frame.curr_x,
            "frame_y": self.capture_frame.curr_y,
            "frame_w": self.capture_frame.curr_w,
            "frame_h": self.capture_frame.curr_h,
            "frame_visible": self.frame_visible,
            "frame_opacity": self.frame_opacity_var.get(),
            "common_save_folder": self.common_save_folder,
            "delay_seconds": self.delay_seconds_var.get(),
            "auto_hide_enabled": self.auto_hide_enabled_var.get(),
            "auto_hide_seconds": self.auto_hide_seconds_var.get(),
            "show_in_explorer": self.show_in_explorer_var.get(),
            "jpeg_quality": self.jpeg_quality
        }
        try:
            with open(APP_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"状態保存エラー: {e}")

    def _on_close(self):
        if getattr(self, "_capture_shutdown", False):
            return
        self._capture_shutdown = True
        queue = self._capture_queue()
        if queue:
            discarded = len(queue)
            queue.clear()
            self.diagnostics.record(
                "CAPTURE_QUEUE_DISCARDED", count=discarded, reason_code="APP_CLOSE",
            )
        if getattr(self, "is_counting_down", False):
            generation = getattr(self, "countdown_generation", 0)
            self._cancel_countdown_timer(generation, "APP_CLOSE")
            self.is_counting_down = False
            self.countdown_remaining = 0
            try:
                self.capture_frame.set_countdown(None)
            except Exception:
                pass
        if getattr(self, "window_picker_active", False):
            self._finish_window_picker(False, "APP_CLOSE")
        if self.auto_hide_loop_id:
            try:
                self.root.after_cancel(self.auto_hide_loop_id)
                self.diagnostics.increment("timer_cancel_count")
                self.diagnostics.record("AUTOHIDE_TIMER_CANCEL", generation=self.auto_hide_generation, reason_code="APP_CLOSE")
            except Exception:
                pass
        if hasattr(self, "hotkey"):
            self.hotkey.stop()
        if hasattr(self, "mouse_hook"):
            self.mouse_hook.stop()
        if hasattr(self, "capturer"):
            self.capturer.shutdown()
        if getattr(self, "instance_guard", None):
            try:
                self.instance_guard.release()
            except Exception:
                pass
        self._save_app_state()
        type(self)._instance_count = max(0, type(self)._instance_count - 1)
        self.diagnostics.shutdown()
        self.root.destroy()
        sys.exit(0)


def main():
    guard = SingleInstanceGuard()
    if not guard.acquire():
        try:
            ctypes.windll.user32.MessageBoxW(
                0,
                "Screenshot Presetはすでに起動しています。\nタスクバーのボタンまたは右クリックで表示できます。",
                "Screenshot Preset",
                0x40  # MB_OK | MB_ICONINFORMATION
            )
        except Exception:
            pass
        sys.exit(0)

    try:
        root = tk.Tk()
        app = MainControlApp(root, instance_guard=guard)
        root.mainloop()
    finally:
        guard.release()


if __name__ == "__main__":
    main()
