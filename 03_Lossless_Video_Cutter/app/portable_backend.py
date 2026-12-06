"""Portable, privacy-safe discovery and bounded subprocess support for RDC prototypes.

Only app-local tools/ and third_party/ locations are searched. PATH and arbitrary
working directories are deliberately ignored.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Sequence


@dataclass(frozen=True)
class BackendStatus:
    ffmpeg: Path | None
    ffprobe: Path | None

    @property
    def flags(self) -> dict[str, bool]:
        return {
            "player_gui": True,
            "lossless_cut": self.ffmpeg is not None,
            "review_cache": self.ffmpeg is not None,
            "duration_probe": self.ffprobe is not None,
            "portable_media_backend": self.ffmpeg is not None and self.ffprobe is not None,
        }

    @property
    def missing(self) -> tuple[str, ...]:
        values = []
        if self.ffmpeg is None:
            values.append("ffmpeg")
        if self.ffprobe is None:
            values.append("ffprobe")
        return tuple(values)


class ExecutableResolver:
    """Resolve only from the supplied app root and PyInstaller's private bundle."""

    def __init__(self, app_root: Path | str):
        self.app_root = Path(app_root).resolve()

    def _roots(self) -> tuple[Path, ...]:
        roots = [
            self.app_root,
            self.app_root / "_internal",
        ]
        frozen_root = getattr(sys, "_MEIPASS", None)
        if frozen_root:
            roots.insert(0, Path(frozen_root).resolve())
        # Preserve order and remove duplicates without probing outside these roots.
        unique: list[Path] = []
        for root in roots:
            resolved = root.resolve()
            if resolved not in unique:
                unique.append(resolved)
        return tuple(unique)

    def _find(self, name: str) -> Path | None:
        versioned_tools = Path("third_party") / "ffmpeg-9.0.2-essentials" / "tools"
        relative_candidates = (Path("tools") / name, Path("third_party") / name, versioned_tools / name)
        for root in self._roots():
            for rel in relative_candidates:
                candidate = root / rel
                try:
                    if candidate.is_symlink() or not candidate.is_file():
                        continue
                    resolved = candidate.resolve(strict=True)
                    if not resolved.is_relative_to(root):
                        continue
                    return resolved
                except (OSError, ValueError):
                    continue
        return None

    def discover(self) -> BackendStatus:
        return BackendStatus(self._find("ffmpeg.exe"), self._find("ffprobe.exe"))


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None
    stdout: bytes = b""
    stderr: bytes = b""
    cancelled: bool = False
    timed_out: bool = False


class ProcessRunner:
    """No-shell subprocess runner with cancellation and a hard wall-clock limit."""

    def run(
        self,
        args: Sequence[str | os.PathLike[str]],
        *,
        timeout_seconds: float = 300.0,
        cancel_event: threading.Event | None = None,
    ) -> CommandResult:
        if not args:
            raise ValueError("empty command")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout must be a finite positive number")
        argv = [os.fspath(item) for item in args]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        child = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            creationflags=creationflags,
        )
        deadline = time.monotonic() + timeout_seconds
        outcome = "exit"
        while True:
            if cancel_event is not None and cancel_event.is_set():
                outcome = "cancelled"
                break
            if time.monotonic() >= deadline:
                outcome = "timeout"
                break
            try:
                out, err = child.communicate(timeout=min(0.1, max(0.01, deadline - time.monotonic())))
                return CommandResult(child.returncode, out or b"", err or b"")
            except subprocess.TimeoutExpired:
                continue
        try:
            child.terminate()
        except OSError:
            pass
        try:
            out, err = child.communicate(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                child.kill()
            except OSError:
                pass
            out, err = child.communicate()
        return CommandResult(
            child.returncode,
            out or b"",
            err or b"",
            cancelled=outcome == "cancelled",
            timed_out=outcome == "timeout",
        )


def diagnostic(operation: str, result: CommandResult | None = None, error: BaseException | None = None) -> dict[str, object]:
    """Return metadata only; never include command arguments, paths, or stderr."""
    category = "none"
    if error is not None:
        category = type(error).__name__
    elif result is not None:
        if result.cancelled:
            category = "cancelled"
        elif result.timed_out:
            category = "timeout"
        elif result.exit_code not in (0, None):
            category = "nonzero_exit"
        else:
            category = "none"
    return {
        "operation": str(operation)[:48],
        "outcome": category,
        "exitCode": result.exit_code if result else None,
        "stdoutBytes": len(result.stdout) if result else 0,
        "stderrBytes": len(result.stderr) if result else 0,
    }


def probe_metadata(
    status: BackendStatus,
    media_path: Path | str,
    *,
    runner: ProcessRunner | None = None,
    timeout_seconds: float = 15.0,
) -> dict[str, object]:
    if status.ffprobe is None:
        raise RuntimeError("FFPROBE_UNAVAILABLE")
    source = Path(media_path).resolve(strict=True)
    result = (runner or ProcessRunner()).run(
        [
            str(status.ffprobe), "-v", "error", "-show_format", "-show_streams",
            "-of", "json", str(source),
        ],
        timeout_seconds=timeout_seconds,
    )
    if result.timed_out:
        raise TimeoutError("FFPROBE_TIMEOUT")
    if result.exit_code != 0:
        raise RuntimeError("FFPROBE_FAILED")
    try:
        payload = json.loads(result.stdout.decode("utf-8", "replace"))
        raw_duration = float(payload.get("format", {}).get("duration", "0"))
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("FFPROBE_INVALID_OUTPUT") from exc
    if not math.isfinite(raw_duration) or raw_duration <= 0:
        raise RuntimeError("FFPROBE_DURATION_INVALID")
    streams = payload.get("streams", [])
    video = next((item for item in streams if item.get("codec_type") == "video"), {})
    # Whitelisted facts only. The path and arbitrary tags are intentionally dropped.
    return {
        "duration_ms": round(raw_duration * 1000),
        "width": int(video.get("width", 0) or 0),
        "height": int(video.get("height", 0) or 0),
        "video_codec": str(video.get("codec_name", "other"))[:32],
    }
