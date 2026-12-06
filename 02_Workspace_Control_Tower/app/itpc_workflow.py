"""ITPC Work Cassette (ITPC作業カセット) V1 Workflow Engine.

Automates reception, preflight validation, sandboxed extraction, and entrypoint
execution for ChatGPT-generated ITPC packages (.zip / .itpcpkg).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any
import uuid
import zipfile

if TYPE_CHECKING:
    from .models import Project

from .constants import (

    ITPC_WORKSPACE_DIR,
    PROJECT_ROOT,
    REASON_CODES,
)

ITPC_MANIFEST_NAME = "ITPC_MANIFEST.json"
ITPC_FORMAT = "ITPC_WORK_PACKAGE"
ITPC_VERSION = 1
ITPC_MAGIC = "OPEN_SESAME_ITPC"
ALLOWED_ENTRYPOINT_TYPES = frozenset({"bat", "cmd", "python"})
ALLOWED_TARGET_POLICIES = frozenset({"NONE", "D_DEV_REQUIRED"})
MAX_ITPC_RETAINED_PACKAGES = 10

# Generous safety caps: allows large payloads while rejecting malicious bombs
MAX_ZIP_ENTRIES = 20_000
MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024  # 1 GB
MAX_ZIP_COMPRESSION_RATIO = 300.0

_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_S_IFLNK = stat.S_IFLNK if hasattr(stat, "S_IFLNK") else 0o120000
_RESERVED_DEVICE_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)

D_DEV_REASON_MESSAGES: dict[str, str] = {
    "NO_PROJECT_SELECTED": "作業セットが選択されていません。作業セットを選択してください。",
    "D_DEV_NOT_FOUND": "選択中の作業セットに有効なD開発Folder (role=D_DEV) が登録されていません。\nD開発Folderを1つだけ設定してください。",
    "D_DEV_MULTIPLE": "選択中の作業セットに有効なD開発Folder (role=D_DEV) が複数登録されています。\n先頭を自動選択しません。D開発Folderを1つだけ設定してください。",
    "D_DEV_TARGET_MISSING": "登録されているD開発Folderが実在しません。フォルダパスを確認してください。",
    "D_DEV_RESOLVED": "選択中作業セットのD開発Project",
    "TARGET_POLICY_NONE": "Project指定なし",
}


@dataclass(frozen=True)
class ItpcManifest:
    """Parsed and validated ITPC package manifest."""

    format: str
    version: int
    magic: str
    package_id: str
    title: str
    entrypoint: str
    entrypoint_type: str
    root_prefix: str = ""
    target_policy: str = "NONE"
    metadata: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ItpcPreflightResult:
    """Preflight validation result of an ITPC package."""

    ok: bool
    reason_code: str
    manifest: ItpcManifest | None = None
    error_message: str = ""
    entry_count: int = 0
    total_uncompressed_bytes: int = 0


@dataclass(frozen=True)
class ItpcRunResult:
    """Execution result of an ITPC package entrypoint."""

    ok: bool
    exit_code: int
    status: str  # "SUCCESS" / "FAILED" / "ERROR" / "BLOCKED"
    title: str
    package_id: str
    entrypoint: str
    output_preview: str
    stdout_text: str = ""
    stderr_text: str = ""
    work_dir: Path | None = None
    target_dir: Path | None = None
    target_policy: str = "NONE"
    reason_code: str = ""
    error_message: str = ""


def resolve_itpc_target_dir(project: Any, target_policy: str = "NONE") -> tuple[Path | None, str]:
    """Resolve the target directory based on project and manifest target_policy for ITPC V1.2.

    Returns:
        (resolved_path, reason_code)
        If target_policy == "NONE":
            (None, "TARGET_POLICY_NONE")
        If target_policy == "D_DEV_REQUIRED":
            - project is None -> (None, "NO_PROJECT_SELECTED")
            - 0 matching D_DEV items -> (None, "D_DEV_NOT_FOUND")
            - 2+ matching D_DEV items -> (None, "D_DEV_MULTIPLE")
            - target does not exist on disk -> (None, "D_DEV_TARGET_MISSING")
            - exactly 1 valid existing D_DEV folder -> (Path, "D_DEV_RESOLVED")
    """
    policy = (target_policy or "NONE").strip().upper()
    if policy == "NONE":
        return None, "TARGET_POLICY_NONE"

    if project is None:
        return None, "NO_PROJECT_SELECTED"

    items = getattr(project, "items", [])
    # 2. enabled=true の FOLDER item のうち role=="D_DEV" のみ候補とする。
    candidates = [
        item for item in items
        if getattr(item, "enabled", True) is True
        and getattr(item, "item_type", "") == "FOLDER"
        and getattr(item, "role", "") == "D_DEV"
        and getattr(item, "target", "") and str(item.target).strip()
    ]

    if len(candidates) == 0:
        return None, "D_DEV_NOT_FOUND"

    if len(candidates) > 1:
        return None, "D_DEV_MULTIPLE"

    target_str = str(candidates[0].target).strip()
    target_path = Path(target_str)
    # 6. targetが実在するdirectoryであることも確認する。
    if not target_path.is_dir():
        return None, "D_DEV_TARGET_MISSING"

    return target_path.resolve(), "D_DEV_RESOLVED"



def _is_suspicious_archive_name(name: str) -> bool:
    """Check for traversal, drive letters, UNC paths, and ADS."""
    norm = name.replace("\\", "/")
    if norm.startswith("/") or ":" in norm:
        return True
    parts = [part for part in norm.split("/") if part and part != "."]
    if any(part == ".." for part in parts):
        return True
    for part in parts:
        base = part.split(".", 1)[0].casefold()
        if base in _RESERVED_DEVICE_NAMES:
            return True
    return False


def inspect_itpc_package(archive_path: Path | str) -> ItpcPreflightResult:
    """Inspect and validate an ITPC package without extracting full contents."""
    path = Path(archive_path).resolve()
    if not path.is_file():
        return ItpcPreflightResult(
            ok=False,
            reason_code="ITPC_EXTRACT_FAILED",
            error_message=f"ファイルが存在しません: {path.name}",
        )

    if not zipfile.is_zipfile(str(path)):
        return ItpcPreflightResult(
            ok=False,
            reason_code="ITPC_EXTRACT_FAILED",
            error_message="有効なZIP/ITPCパッケージ形式ではありません。",
        )

    try:
        with zipfile.ZipFile(str(path), "r") as zf:
            infolist = zf.infolist()
            if not infolist:
                return ItpcPreflightResult(
                    ok=False,
                    reason_code="ITPC_EXTRACT_FAILED",
                    error_message="アーカイブが空です。",
                )

            if len(infolist) > MAX_ZIP_ENTRIES:
                return ItpcPreflightResult(
                    ok=False,
                    reason_code="ZIP_PATH_UNSAFE",
                    error_message=f"エントリ数が上限({MAX_ZIP_ENTRIES})を超えています。",
                )

            total_uncompressed = 0
            manifest_info: zipfile.ZipInfo | None = None
            manifest_prefix = ""

            for info in infolist:
                if info.flag_bits & 0x1:
                    return ItpcPreflightResult(
                        ok=False,
                        reason_code="ZIP_PATH_UNSAFE",
                        error_message="暗号化されたアーカイブは受け付けられません。",
                    )

                raw_filename = info.filename
                if _is_suspicious_archive_name(raw_filename):
                    return ItpcPreflightResult(
                        ok=False,
                        reason_code="ZIP_PATH_UNSAFE",
                        error_message=f"安全でないパスが含まれています: {raw_filename}",
                    )

                # Symlink / reparse point check
                is_symlink = False
                if (info.external_attr >> 16) & _S_IFLNK == _S_IFLNK:
                    is_symlink = True
                if (info.external_attr & _FILE_ATTRIBUTE_REPARSE_POINT) == _FILE_ATTRIBUTE_REPARSE_POINT:
                    is_symlink = True
                if is_symlink:
                    return ItpcPreflightResult(
                        ok=False,
                        reason_code="ZIP_PATH_UNSAFE",
                        error_message=f"シンボリックリンクは禁止されています: {raw_filename}",
                    )

                total_uncompressed += info.file_size
                if total_uncompressed > MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES:
                    return ItpcPreflightResult(
                        ok=False,
                        reason_code="ZIP_PATH_UNSAFE",
                        error_message="展開後サイズが上限(1GB)を超えています。",
                    )

                norm_name = raw_filename.replace("\\", "/").strip("/")
                parts = norm_name.split("/")
                # Find ITPC_MANIFEST.json at root or top-level folder
                if parts[-1].casefold() == ITPC_MANIFEST_NAME.casefold():
                    if len(parts) == 1:
                        manifest_info = info
                        manifest_prefix = ""
                    elif len(parts) == 2 and manifest_info is None:
                        manifest_info = info
                        manifest_prefix = parts[0]

            if manifest_info is None:
                return ItpcPreflightResult(
                    ok=False,
                    reason_code="ITPC_MANIFEST_MISSING",
                    error_message=f"パッケージルートに {ITPC_MANIFEST_NAME} が見つかりません。",
                )

            # Read and parse ITPC_MANIFEST.json
            try:
                manifest_bytes = zf.read(manifest_info)
                manifest_data = json.loads(manifest_bytes.decode("utf-8-sig"))
            except Exception as exc:
                return ItpcPreflightResult(
                    ok=False,
                    reason_code="ITPC_MANIFEST_INVALID",
                    error_message=f"マニフェストJSONの解析に失敗しました: {exc}",
                )

            if not isinstance(manifest_data, dict):
                return ItpcPreflightResult(
                    ok=False,
                    reason_code="ITPC_MANIFEST_INVALID",
                    error_message="マニフェストがJSONオブジェクトではありません。",
                )

            fmt = manifest_data.get("format")
            if fmt != ITPC_FORMAT:
                return ItpcPreflightResult(
                    ok=False,
                    reason_code="ITPC_MANIFEST_INVALID",
                    error_message=f"format不一致: '{fmt}' != '{ITPC_FORMAT}'",
                )

            ver = manifest_data.get("version")
            if ver != ITPC_VERSION:
                return ItpcPreflightResult(
                    ok=False,
                    reason_code="ITPC_MANIFEST_INVALID",
                    error_message=f"version未対応: '{ver}' (対応バージョン: {ITPC_VERSION})",
                )

            magic = manifest_data.get("magic")
            if magic != ITPC_MAGIC:
                return ItpcPreflightResult(
                    ok=False,
                    reason_code="ITPC_MAGIC_MISMATCH",
                    error_message=f"magic不一致: '{magic}' != '{ITPC_MAGIC}'",
                )

            pkg_id = str(manifest_data.get("package_id") or "").strip()
            if not pkg_id:
                return ItpcPreflightResult(
                    ok=False,
                    reason_code="ITPC_MANIFEST_INVALID",
                    error_message="package_idが空または未定義です。",
                )

            title = str(manifest_data.get("title") or "").strip() or pkg_id
            entrypoint = str(manifest_data.get("entrypoint") or "").strip()
            if not entrypoint or _is_suspicious_archive_name(entrypoint):
                return ItpcPreflightResult(
                    ok=False,
                    reason_code="ITPC_MANIFEST_INVALID",
                    error_message=f"不正なentrypoint指定です: '{entrypoint}'",
                )

            ep_type = str(manifest_data.get("entrypoint_type") or "").strip().lower()
            if ep_type not in ALLOWED_ENTRYPOINT_TYPES:
                return ItpcPreflightResult(
                    ok=False,
                    reason_code="ITPC_ENTRYPOINT_UNSUPPORTED",
                    error_message=f"未対応のentrypoint_typeです: '{ep_type}' (対応: {list(ALLOWED_ENTRYPOINT_TYPES)})",
                )

            # Check if entrypoint file exists in zip
            expected_ep_norm = (f"{manifest_prefix}/{entrypoint}" if manifest_prefix else entrypoint).replace("\\", "/").casefold()
            ep_found = any(
                info.filename.replace("\\", "/").strip("/").casefold() == expected_ep_norm
                for info in infolist
            )
            if not ep_found:
                return ItpcPreflightResult(
                    ok=False,
                    reason_code="ITPC_ENTRYPOINT_MISSING",
                    error_message=f"entrypointファイルが見つかりません: '{entrypoint}'",
                )

            raw_policy = manifest_data.get("target_policy")
            if raw_policy is None or str(raw_policy).strip() == "":
                target_policy = "NONE"
            else:
                target_policy = str(raw_policy).strip().upper()
                if target_policy not in ALLOWED_TARGET_POLICIES:
                    return ItpcPreflightResult(
                        ok=False,
                        reason_code="ITPC_MANIFEST_INVALID",
                        error_message=f"未対応のtarget_policyです: '{raw_policy}' (対応: {sorted(ALLOWED_TARGET_POLICIES)})",
                    )

            manifest = ItpcManifest(
                format=fmt,
                version=int(ver),
                magic=magic,
                package_id=pkg_id,
                title=title,
                entrypoint=entrypoint,
                entrypoint_type=ep_type,
                root_prefix=manifest_prefix,
                target_policy=target_policy,
                metadata=manifest_data.get("metadata", {}) if isinstance(manifest_data.get("metadata"), dict) else {},
            )


            return ItpcPreflightResult(
                ok=True,
                reason_code="ITPC_PREFLIGHT_OK",
                manifest=manifest,
                entry_count=len(infolist),
                total_uncompressed_bytes=total_uncompressed,
            )
    except Exception as exc:
        return ItpcPreflightResult(
            ok=False,
            reason_code="ITPC_EXTRACT_FAILED",
            error_message=f"パッケージ検査エラー: {exc}",
        )


def clean_old_itpc_packages(workspace_root: Path, max_keep: int = MAX_ITPC_RETAINED_PACKAGES) -> None:
    """Retain only the most recent N package directories, removing older ones."""
    if not workspace_root.is_dir():
        return

    subdirs: list[Path] = [p for p in workspace_root.iterdir() if p.is_dir()]
    if len(subdirs) <= max_keep:
        return

    # Sort by directory modification time descending
    subdirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    to_delete = subdirs[max_keep:]
    for old_dir in to_delete:
        try:
            shutil.rmtree(old_dir, ignore_errors=True)
        except Exception:
            pass


def extract_itpc_package(
    archive_path: Path | str,
    workspace_root: Path | str | None = None,
) -> tuple[Path, ItpcManifest]:
    """Safely extract ITPC package to a dedicated bounded workspace folder.

    Returns (work_dir, manifest).
    Raises ValueError / RuntimeError on failure.
    """
    path = Path(archive_path).resolve()
    preflight = inspect_itpc_package(path)
    if not preflight.ok or preflight.manifest is None:
        raise ValueError(f"ITPC_PREFLIGHT_FAILED: {preflight.error_message} ({preflight.reason_code})")

    manifest = preflight.manifest
    ws_root = Path(workspace_root).resolve() if workspace_root else ITPC_WORKSPACE_DIR.resolve()
    ws_root.mkdir(parents=True, exist_ok=True)

    # Clean old packages before extracting a new one
    clean_old_itpc_packages(ws_root, max_keep=MAX_ITPC_RETAINED_PACKAGES - 1)

    # Create dedicated folder
    safe_pkg_id = re.sub(r"[^A-Za-z0-9_-]", "_", manifest.package_id)[:32]
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    folder_name = f"{timestamp}_{safe_pkg_id}_{uuid.uuid4().hex[:6]}"
    target_dir = ws_root / folder_name

    staging_dir = ws_root / f".staging_{uuid.uuid4().hex}"
    staging_dir.mkdir(parents=True, exist_ok=False)

    try:
        with zipfile.ZipFile(str(path), "r") as zf:
            for info in zf.infolist():
                norm = info.filename.replace("\\", "/").lstrip("/")
                if not norm:
                    continue
                dest_file = (staging_dir / norm).resolve()
                if staging_dir not in dest_file.parents and dest_file != staging_dir:
                    raise RuntimeError("PATH_TRAVERSAL_DETECTED")

                if info.is_dir():
                    dest_file.mkdir(parents=True, exist_ok=True)
                else:
                    dest_file.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as source, dest_file.open("wb") as target:
                        shutil.copyfileobj(source, target)

        # If manifest was inside a root prefix folder, work_dir is that folder
        work_dir = (staging_dir / manifest.root_prefix).resolve() if manifest.root_prefix else staging_dir
        if staging_dir not in work_dir.parents and work_dir != staging_dir:
            raise RuntimeError("PREFIX_TRAVERSAL_DETECTED")

        # Atomic move to final target_dir
        staging_dir.rename(target_dir)
        final_work_dir = (target_dir / manifest.root_prefix).resolve() if manifest.root_prefix else target_dir
        return final_work_dir, manifest

    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        shutil.rmtree(target_dir, ignore_errors=True)
        raise


def resolve_python_interpreter() -> str:
    """Return project .venv python if present, else sys.executable."""
    project_venv_py = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
    if project_venv_py.is_file():
        return str(project_venv_py.resolve())
    return sys.executable


def execute_itpc_entrypoint(
    work_dir: Path,
    manifest: ItpcManifest,
    timeout_seconds: int = 180,
    target_dir: str | Path | None = None,
    target_policy: str = "NONE",
) -> ItpcRunResult:
    """Execute the manifest entrypoint in work_dir and capture output."""
    work_dir = Path(work_dir).resolve()
    resolved_target: Path | None = Path(target_dir).resolve() if target_dir else None
    policy = getattr(manifest, "target_policy", target_policy) or "NONE"
    entrypoint_path = (work_dir / manifest.entrypoint).resolve()

    if not entrypoint_path.is_file():
        return ItpcRunResult(
            ok=False,
            exit_code=-1,
            status="ERROR",
            title=manifest.title,
            package_id=manifest.package_id,
            entrypoint=manifest.entrypoint,
            output_preview="エントリーポイントファイルが存在しません。",
            work_dir=work_dir,
            target_dir=resolved_target,
            target_policy=policy,
            error_message=f"ファイル不在: {manifest.entrypoint}",
        )

    ep_type = manifest.entrypoint_type.lower()
    cmd: list[str]
    if ep_type in ("bat", "cmd"):
        cmd = ["cmd.exe", "/c", str(entrypoint_path)]
    elif ep_type == "python":
        py_exe = resolve_python_interpreter()
        cmd = [py_exe, str(entrypoint_path)]
    else:
        return ItpcRunResult(
            ok=False,
            exit_code=-1,
            status="ERROR",
            title=manifest.title,
            package_id=manifest.package_id,
            entrypoint=manifest.entrypoint,
            output_preview=f"未対応の形式です: {ep_type}",
            work_dir=work_dir,
            target_dir=resolved_target,
            target_policy=policy,
            error_message=f"未対応形式: {ep_type}",
        )

    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["ITPC_PACKAGE_ID"] = manifest.package_id
    env["ITPC_WORKSPACE_DIR"] = str(work_dir)
    if resolved_target is not None:
        env["ITPC_TARGET_DIR"] = str(resolved_target)

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(work_dir),
            capture_output=True,
            text=False,
            timeout=timeout_seconds,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        exit_code = proc.returncode

        # Decode stdout and stderr
        def _decode_stream(raw: bytes) -> str:
            if not raw:
                return ""
            for encoding in ("utf-8", "cp932", "latin-1"):
                try:
                    return raw.decode(encoding)
                except UnicodeDecodeError:
                    continue
            return raw.decode("utf-8", errors="replace")

        stdout_str = _decode_stream(proc.stdout)
        stderr_str = _decode_stream(proc.stderr)

        combined = []
        if stdout_str.strip():
            combined.append(stdout_str.strip())
        if stderr_str.strip():
            combined.append("[STDERR]\n" + stderr_str.strip())

        full_output = "\n\n".join(combined) if combined else "(出力なし)"
        # Summary preview: up to first 2000 chars or last 2000 chars if huge
        if len(full_output) > 3000:
            preview = full_output[:1500] + "\n\n... (中略) ...\n\n" + full_output[-1500:]
        else:
            preview = full_output

        status_label = "SUCCESS" if exit_code == 0 else "FAILED"
        return ItpcRunResult(
            ok=(exit_code == 0),
            exit_code=exit_code,
            status=status_label,
            title=manifest.title,
            package_id=manifest.package_id,
            entrypoint=manifest.entrypoint,
            output_preview=preview,
            stdout_text=stdout_str,
            stderr_text=stderr_str,
            work_dir=work_dir,
            target_dir=resolved_target,
            target_policy=policy,
        )

    except subprocess.TimeoutExpired:
        return ItpcRunResult(
            ok=False,
            exit_code=-2,
            status="TIMEOUT",
            title=manifest.title,
            package_id=manifest.package_id,
            entrypoint=manifest.entrypoint,
            output_preview=f"実行が制限時間 ({timeout_seconds}秒) を超過しました。",
            work_dir=work_dir,
            target_dir=resolved_target,
            target_policy=policy,
            error_message="タイムアウト",
        )
    except Exception as exc:
        return ItpcRunResult(
            ok=False,
            exit_code=-3,
            status="ERROR",
            title=manifest.title,
            package_id=manifest.package_id,
            entrypoint=manifest.entrypoint,
            output_preview=f"プロセス起動例外: {exc}",
            work_dir=work_dir,
            target_dir=resolved_target,
            target_policy=policy,
            error_message=str(exc),
        )


