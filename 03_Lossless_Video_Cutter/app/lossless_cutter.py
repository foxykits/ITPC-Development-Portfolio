"""Safe stream-copy cutter prototype. It never transcodes or overwrites."""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import threading
import uuid

from portable_backend import CommandResult, ProcessRunner


@dataclass(frozen=True)
class CutResult:
    outcome: str
    error_code: str
    elapsed_seconds: float | None = None
    output_bytes: int = 0
    stream_copy: bool = True
    accuracy_note: str = (
        "Stream copy is keyframe-aligned; the actual first/last decoded frames "
        "may differ from requested seconds."
    )


def _validated_range(start_seconds: float, end_seconds: float) -> tuple[float, float]:
    start = float(start_seconds)
    end = float(end_seconds)
    if not math.isfinite(start) or not math.isfinite(end):
        raise ValueError("INVALID_TIME")
    if start < 0 or end <= start:
        raise ValueError("INVALID_RANGE")
    return start, end


def build_cut_command(
    ffmpeg: Path | str,
    source: Path | str,
    temporary_output: Path | str,
    start_seconds: float,
    end_seconds: float,
) -> list[str]:
    start, end = _validated_range(start_seconds, end_seconds)
    src = Path(source).resolve(strict=True)
    tmp = Path(temporary_output).resolve()
    if src == tmp:
        raise ValueError("SOURCE_EQUALS_OUTPUT")
    if tmp.exists():
        raise FileExistsError("TEMP_OUTPUT_EXISTS")
    if not tmp.suffix:
        raise ValueError("OUTPUT_EXTENSION_REQUIRED")
    return [
        str(Path(ffmpeg).resolve(strict=True)),
        "-hide_banner", "-nostdin", "-v", "error", "-n",
        "-ss", f"{start:.3f}", "-i", str(src),
        "-t", f"{end - start:.3f}", "-map", "0",
        "-c", "copy", "-avoid_negative_ts", "make_zero",
        str(tmp),
    ]


def _remove_own_temp(path: Path) -> None:
    try:
        if path.is_file() and not path.is_symlink():
            path.unlink()
    except OSError:
        pass


def cut_lossless(
    source: Path | str,
    destination: Path | str,
    start_seconds: float,
    end_seconds: float,
    *,
    ffmpeg: Path | str,
    runner: ProcessRunner | object | None = None,
    timeout_seconds: float = 300.0,
    cancel_event: threading.Event | None = None,
) -> CutResult:
    """Run stream-copy into a unique sibling temp, then hard-link without overwrite."""
    import time

    began = time.monotonic()
    src = Path(source).resolve(strict=True)
    dest = Path(destination).resolve()
    if not src.is_file():
        return CutResult("FAILED", "SOURCE_NOT_FILE")
    if src == dest:
        return CutResult("FAILED", "SOURCE_EQUALS_OUTPUT")
    if dest.exists() or dest.is_symlink():
        return CutResult("REFUSED", "DESTINATION_EXISTS")
    if not dest.parent.is_dir():
        return CutResult("FAILED", "DESTINATION_DIRECTORY_MISSING")
    try:
        _validated_range(start_seconds, end_seconds)
    except ValueError as exc:
        return CutResult("REFUSED", str(exc))
    temp = dest.with_name(f".{dest.stem}.{uuid.uuid4().hex}.partial{dest.suffix}")
    try:
        command = build_cut_command(ffmpeg, src, temp, start_seconds, end_seconds)
    except (OSError, ValueError, FileNotFoundError) as exc:
        return CutResult("FAILED", type(exc).__name__)
    adapter = runner or ProcessRunner()
    try:
        result: CommandResult = adapter.run(
            command, timeout_seconds=timeout_seconds, cancel_event=cancel_event
        )
    except Exception as exc:
        _remove_own_temp(temp)
        return CutResult("FAILED", type(exc).__name__)
    if result.cancelled:
        _remove_own_temp(temp)
        return CutResult("CANCELLED", "CANCELLED", time.monotonic() - began)
    if result.timed_out:
        _remove_own_temp(temp)
        return CutResult("FAILED", "TIMEOUT", time.monotonic() - began)
    if result.exit_code != 0:
        _remove_own_temp(temp)
        return CutResult("FAILED", "FFMPEG_EXIT", time.monotonic() - began)
    try:
        if not temp.is_file() or temp.stat().st_size <= 0:
            _remove_own_temp(temp)
            return CutResult("FAILED", "OUTPUT_EMPTY", time.monotonic() - began)
        size = temp.stat().st_size
        # Creating a hard link is atomic and fails if destination appeared meanwhile.
        # There is deliberately no replace/overwrite fallback on filesystems without it.
        os.link(temp, dest)
        temp.unlink()
        return CutResult("PASS", "NONE", time.monotonic() - began, size)
    except FileExistsError:
        _remove_own_temp(temp)
        return CutResult("REFUSED", "DESTINATION_EXISTS", time.monotonic() - began)
    except OSError:
        _remove_own_temp(temp)
        return CutResult("FAILED", "ATOMIC_FINALIZE_UNAVAILABLE", time.monotonic() - began)
