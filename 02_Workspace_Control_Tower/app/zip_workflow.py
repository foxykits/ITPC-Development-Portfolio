"""Pure Python standard-library ZIP work-package workflow.

Provides safe preflight, sandboxed staging extraction, unique folder resolution,
and single-candidate launcher detection without blocking the UI or risking path traversal.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import uuid
import zipfile

from .constants import (
    REASON_CODES,
)

# Safety caps: generous for normal human packages, protective against bombs
MAX_ZIP_ENTRIES = 10_000
MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES = 500 * 1024 * 1024  # 500 MB
MAX_ZIP_COMPRESSION_RATIO = 200.0
LAUNCHER_PRIMARY_NAME = "01_RUN_THIS.bat"

# File attribute flags
_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_S_IFLNK = stat.S_IFLNK if hasattr(stat, "S_IFLNK") else 0o120000


@dataclass(frozen=True)
class ZipPreflightResult:
    """Preflight check result containing safe metrics and reason code."""

    ok: bool
    reason_code: str
    entry_count: int = 0
    total_uncompressed_bytes: int = 0
    launcher_candidate_name: str | None = None


@dataclass(frozen=True)
class ZipExtractResult:
    """Extraction result containing the final safe destination and launcher."""

    ok: bool
    reason_code: str
    destination_dir: Path | None = None
    launcher_path: Path | None = None


@dataclass(frozen=True)
class ZipLaunchResult:
    """Non-blocking process launch result."""

    ok: bool
    reason_code: str
    pid: int | None = None
    process: subprocess.Popen | None = None


def is_entry_safe(info: zipfile.ZipInfo) -> bool:
    """Return True if archive entry passes path traversal and security checks."""
    # Reject encrypted entries
    if info.flag_bits & 0x1:
        return False

    # Check for symlink / reparse point in external_attr
    hi_word = info.external_attr >> 16
    if (hi_word & 0o170000) == _S_IFLNK:
        return False
    if info.external_attr & _FILE_ATTRIBUTE_REPARSE_POINT:
        return False

    name = info.filename
    # Reject NUL byte
    if "\0" in name:
        return False

    # Reject colon (ADS or drive letters)
    if ":" in name:
        return False

    # Normalize separators to slash
    normalized = name.replace("\\", "/")

    # Reject UNC or leading slash (absolute)
    if normalized.startswith("/") or name.startswith("\\\\"):
        return False

    # Check components
    parts = normalized.split("/")
    for part in parts:
        if part == "..":
            return False

    return True


def preflight_zip(zip_path: Path | str) -> ZipPreflightResult:
    """Scan archive members for safety constraints before any file is extracted."""
    path = Path(zip_path)
    if not path.is_file():
        return ZipPreflightResult(
            ok=False,
            reason_code="ZIP_PATH_UNSAFE",
        )

    try:
        with zipfile.ZipFile(path, "r") as zf:
            infolist = zf.infolist()
            if len(infolist) > MAX_ZIP_ENTRIES:
                return ZipPreflightResult(
                    ok=False,
                    reason_code="ZIP_PATH_UNSAFE",
                    entry_count=len(infolist),
                )

            total_uncompressed = 0
            total_compressed = 0
            launcher_candidates: list[str] = []

            for info in infolist:
                if not is_entry_safe(info):
                    return ZipPreflightResult(
                        ok=False,
                        reason_code="ZIP_PATH_UNSAFE",
                        entry_count=len(infolist),
                    )

                total_uncompressed += info.file_size
                total_compressed += info.compress_size

                # Check launcher candidate: 01_RUN_THIS.bat
                norm = info.filename.replace("\\", "/").strip("/")
                parts = norm.split("/")
                if len(parts) == 1 and parts[0].lower() == LAUNCHER_PRIMARY_NAME.lower():
                    launcher_candidates.append(parts[0])
                elif len(parts) == 2 and parts[1].lower() == LAUNCHER_PRIMARY_NAME.lower():
                    launcher_candidates.append(parts[1])

            if total_uncompressed > MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES:
                return ZipPreflightResult(
                    ok=False,
                    reason_code="ZIP_PATH_UNSAFE",
                    entry_count=len(infolist),
                    total_uncompressed_bytes=total_uncompressed,
                )

            # Check compression ratio if compressed size is significant (> 100KB)
            if total_compressed > 100 * 1024:
                ratio = total_uncompressed / total_compressed
                if ratio > MAX_ZIP_COMPRESSION_RATIO:
                    return ZipPreflightResult(
                        ok=False,
                        reason_code="ZIP_PATH_UNSAFE",
                        entry_count=len(infolist),
                        total_uncompressed_bytes=total_uncompressed,
                    )

            chosen_launcher: str | None = None
            if len(launcher_candidates) == 1:
                chosen_launcher = launcher_candidates[0]

            return ZipPreflightResult(
                ok=True,
                reason_code="ZIP_PREFLIGHT_OK",
                entry_count=len(infolist),
                total_uncompressed_bytes=total_uncompressed,
                launcher_candidate_name=chosen_launcher,
            )
    except (zipfile.BadZipFile, OSError, KeyError, ValueError):
        return ZipPreflightResult(
            ok=False,
            reason_code="ZIP_PATH_UNSAFE",
        )


def resolve_unique_extract_dir(parent_dir: Path, base_name: str) -> Path:
    """Find a non-existing destination directory name like base_name, base_name (2), etc."""
    candidate = parent_dir / base_name
    if not candidate.exists():
        return candidate
    counter = 2
    while counter < 10_000:
        candidate = parent_dir / f"{base_name} ({counter})"
        if not candidate.exists():
            return candidate
        counter += 1
    # Fallback with uuid if 10000 collisions exist
    return parent_dir / f"{base_name}_{uuid.uuid4().hex[:8]}"


def find_launcher(target_dir: Path) -> Path | None:
    """Locate 01_RUN_THIS.bat directly in target_dir or in a single top-level child directory."""
    if not target_dir.is_dir():
        return None

    # Check root of target_dir
    root_bat = target_dir / LAUNCHER_PRIMARY_NAME
    if root_bat.is_file():
        return root_bat

    # Case-insensitive root search
    for item in target_dir.iterdir():
        if item.is_file() and item.name.lower() == LAUNCHER_PRIMARY_NAME.lower():
            return item

    # Check single top-level subdirectory
    subdirs = [p for p in target_dir.iterdir() if p.is_dir()]
    candidates: list[Path] = []
    for sdir in subdirs:
        sub_bat = sdir / LAUNCHER_PRIMARY_NAME
        if sub_bat.is_file():
            candidates.append(sub_bat)
        else:
            for item in sdir.iterdir():
                if item.is_file() and item.name.lower() == LAUNCHER_PRIMARY_NAME.lower():
                    candidates.append(item)

    if len(candidates) == 1:
        return candidates[0]

    return None


def extract_zip_safely(
    zip_path: Path | str,
    target_parent: Path | str | None = None,
) -> ZipExtractResult:
    """Preflight and safely extract archive into a unique sibling directory via staging.

    The original zip file is never deleted or altered.
    """
    path = Path(zip_path).resolve()
    preflight = preflight_zip(path)
    if not preflight.ok:
        return ZipExtractResult(
            ok=False,
            reason_code=preflight.reason_code,
        )

    parent_dir = Path(target_parent).resolve() if target_parent else path.parent
    base_folder_name = path.stem or "extracted_package"
    final_dir = resolve_unique_extract_dir(parent_dir, base_folder_name)

    # Staging directory next to final target
    staging_dir = parent_dir / f"._staging_{base_folder_name}_{uuid.uuid4().hex[:8]}"

    try:
        staging_dir.mkdir(parents=True, exist_ok=False)
        with zipfile.ZipFile(path, "r") as zf:
            for info in zf.infolist():
                # Extract member safely
                norm = info.filename.replace("\\", "/").lstrip("/")
                dest_file = (staging_dir / norm).resolve()

                # Guard destination path to stay inside staging_dir
                try:
                    dest_file.relative_to(staging_dir.resolve())
                except ValueError:
                    shutil.rmtree(staging_dir, ignore_errors=True)
                    return ZipExtractResult(
                        ok=False,
                        reason_code="ZIP_PATH_UNSAFE",
                    )

                if info.is_dir():
                    dest_file.mkdir(parents=True, exist_ok=True)
                else:
                    dest_file.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as src, open(dest_file, "wb") as dst:
                        shutil.copyfileobj(src, dst)

        # Atomic commit
        staging_dir.rename(final_dir)
    except Exception:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        return ZipExtractResult(
            ok=False,
            reason_code="ZIP_EXTRACT_FAILED",
        )

    # Detect launcher
    launcher = find_launcher(final_dir)
    reason = "ZIP_LAUNCHER_FOUND" if launcher is not None else "ZIP_LAUNCHER_NOT_FOUND"

    return ZipExtractResult(
        ok=True,
        reason_code=reason,
        destination_dir=final_dir,
        launcher_path=launcher,
    )


def launch_bat_async(bat_path: Path | str) -> ZipLaunchResult:
    """Asynchronously launch the bat in a visible new console without blocking the caller."""
    path = Path(bat_path).resolve()
    if not path.is_file():
        return ZipLaunchResult(
            ok=False,
            reason_code="ZIP_LAUNCH_FAILED",
        )

    creationflags = 0
    if sys.platform == "win32":
        creationflags = subprocess.CREATE_NEW_CONSOLE

    try:
        proc = subprocess.Popen(
            [str(path)],
            cwd=str(path.parent),
            creationflags=creationflags,
        )
        return ZipLaunchResult(
            ok=True,
            reason_code="ZIP_LAUNCH_OK",
            pid=proc.pid,
            process=proc,
        )
    except Exception:
        return ZipLaunchResult(
            ok=False,
            reason_code="ZIP_LAUNCH_FAILED",
        )
