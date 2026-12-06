"""Read-only capacity preflight and result verification for RDC B002 batches.

This module never invokes FFmpeg, mutates media, or deletes/overwrites files.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Mapping, Sequence


JOURNAL_SCHEMA = 1
MAX_JOURNAL_BYTES = 1_048_576
MAX_SEGMENTS = 500
_ALLOWED_STATES = {"PENDING", "RUNNING", "PREPARED", "SUCCESS", "FAILED", "CANCELLED"}
_SAFE_OUTPUT = re.compile(r"^[^<>:\"/\\|?*\x00]+$")
_SAFE_CODEC = re.compile(r"^[A-Za-z0-9_.+-]{1,48}$")
_SEGMENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class ReviewError(ValueError):
    """Stable, path-free error code for callers and anonymous reports."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class CapacityEstimate:
    status: str
    requested_duration_ms: int | None
    estimated_output_bytes: int | None
    estimated_staging_peak_bytes: int | None
    reserve_bytes: int
    estimated_required_bytes: int | None
    available_free_bytes: int | None
    decision: str
    human_ack_required: bool
    note: str
    reason_code: str

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "requested_duration_ms": self.requested_duration_ms,
            "estimated_output_bytes": self.estimated_output_bytes,
            "estimated_staging_peak_bytes": self.estimated_staging_peak_bytes,
            "reserve_bytes": self.reserve_bytes,
            "estimated_required_bytes": self.estimated_required_bytes,
            "available_free_bytes": self.available_free_bytes,
            "decision": self.decision,
            "human_ack_required": self.human_ack_required,
            "estimate_is_not_measurement": True,
            "note": self.note,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class BeforeRunSnapshot:
    """In-memory evidence; callers should not serialize paths or send this object."""

    source_fingerprint: str
    source_size_bytes: int
    outputs: Mapping[str, Mapping[str, object] | None]


def _integer(value: object, *, minimum: int = 0) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return None
    return value


def _segment_duration(item: Mapping[str, object]) -> int | None:
    start = _integer(item.get("start_ms"))
    end = _integer(item.get("end_ms"), minimum=1)
    if start is None or end is None or end <= start:
        return None
    return end - start


def _get_free_bytes(output_dir: Path | str | None, available_bytes: int | None) -> int | None:
    if available_bytes is not None:
        return _integer(available_bytes)
    if output_dir is None:
        return None
    try:
        directory = Path(output_dir)
        if directory.is_symlink() or not directory.is_dir():
            return None
        return int(shutil.disk_usage(directory).free)
    except (OSError, TypeError, ValueError):
        return None


def estimate_capacity(
    segments: Sequence[Mapping[str, object]],
    source_metadata: Mapping[str, object],
    *,
    output_dir: Path | str | None = None,
    available_bytes: int | None = None,
    reserve_bytes: int = 64 * 1024 * 1024,
    margin_fraction: float = 0.25,
    human_acknowledged_unknown: bool = False,
) -> CapacityEstimate:
    """Estimate retained output space from B002 segment records and source metadata.

    B002 serializes segments as start_ms/end_ms and source_metadata as duration_ms,
    size_bytes, and optional bit_rate. The B002 staging file is atomically hard-linked
    into place on the same volume, so the staging name does not double physical usage.
    """
    note = (
        "Estimated from average source bitrate with container/keyframe variation margin; "
        "stream-copy duration can differ. Free space can change concurrently. "
        "This is advisory and never starts processing."
    )
    reserve = _integer(reserve_bytes)
    margin_ok = isinstance(margin_fraction, (int, float)) and not isinstance(margin_fraction, bool)
    if reserve is None or not margin_ok or not math.isfinite(float(margin_fraction)) or not (0 <= margin_fraction <= 3):
        return CapacityEstimate("UNKNOWN", None, None, None, 0, None, _get_free_bytes(output_dir, available_bytes),
                                "REVIEW_REQUIRED", True, note, "ESTIMATE_INPUT_INVALID")
    if not segments or len(segments) > MAX_SEGMENTS:
        return CapacityEstimate("UNKNOWN", None, None, None, reserve, None, _get_free_bytes(output_dir, available_bytes),
                                "REVIEW_REQUIRED", True, note, "SEGMENT_COUNT_INVALID")
    durations = [_segment_duration(item) for item in segments]
    if any(value is None for value in durations):
        return CapacityEstimate("UNKNOWN", None, None, None, reserve, None, _get_free_bytes(output_dir, available_bytes),
                                "REVIEW_REQUIRED", True, note, "SEGMENT_RANGE_INVALID")
    requested_ms = sum(int(value) for value in durations if value is not None)
    source_duration = _integer(source_metadata.get("duration_ms"), minimum=1)
    source_size = _integer(source_metadata.get("size_bytes"), minimum=1)
    explicit_rate = source_metadata.get("bit_rate")
    rate_bps = None
    if isinstance(explicit_rate, (int, float)) and not isinstance(explicit_rate, bool):
        if math.isfinite(float(explicit_rate)) and float(explicit_rate) > 0:
            rate_bps = float(explicit_rate)
    if rate_bps is None and source_duration and source_size:
        # B002 does not persist bit_rate. Use whole-file average rate when available.
        rate_bps = source_size * 8_000.0 / source_duration
    free_bytes = _get_free_bytes(output_dir, available_bytes)
    if requested_ms <= 0 or source_duration is None or source_size is None or rate_bps is None or free_bytes is None:
        return CapacityEstimate("UNKNOWN", requested_ms, None, None, reserve, None, free_bytes,
                                "ALLOW_ONLY_AFTER_HUMAN_REVIEW" if human_acknowledged_unknown else "REVIEW_REQUIRED",
                                not human_acknowledged_unknown, note, "CAPACITY_OR_SOURCE_METADATA_UNKNOWN")
    per_segment: list[int] = []
    for duration_ms in durations:
        payload = math.ceil(rate_bps * int(duration_ms) / 8_000.0)
        # Container index/header allowance per output, then a configurable uncertainty margin.
        container_allowance = max(4096, math.ceil(payload * 0.02))
        per_segment.append(math.ceil((payload + container_allowance) * (1.0 + float(margin_fraction))))
    estimated_output = sum(per_segment)
    required = estimated_output + reserve
    staging_peak = max(per_segment)
    if free_bytes < required:
        return CapacityEstimate("INSUFFICIENT", requested_ms, estimated_output, staging_peak, reserve, required,
                                free_bytes, "BLOCK", False, note, "FREE_SPACE_BELOW_ESTIMATE")
    return CapacityEstimate("ESTIMATED_FIT", requested_ms, estimated_output, staging_peak, reserve, required,
                            free_bytes, "REVIEW_BEFORE_START", False, note, "ESTIMATED_MARGIN_AVAILABLE")


def _file_snapshot(path: Path) -> dict[str, object] | None:
    if path.is_symlink():
        raise ReviewError("SYMLINK_REFUSED")
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ReviewError("FILE_UNREADABLE") from exc
    if not path.is_file():
        raise ReviewError("NOT_A_REGULAR_FILE")
    size = int(stat.st_size)
    digest = hashlib.sha256()
    width = 65536
    offsets = sorted(set((0, max(0, size // 2 - width // 2), max(0, size - width))))
    try:
        with path.open("rb") as handle:
            for offset in offsets:
                handle.seek(offset)
                chunk = handle.read(width)
                digest.update(offset.to_bytes(8, "big", signed=False))
                digest.update(len(chunk).to_bytes(8, "big", signed=False))
                digest.update(chunk)
    except OSError as exc:
        raise ReviewError("FILE_UNREADABLE") from exc
    after = path.stat()
    if (stat.st_size, stat.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ReviewError("FILE_CHANGED_DURING_SNAPSHOT")
    return {"size_bytes": size, "mtime_ns": int(stat.st_mtime_ns), "sample_sha256": digest.hexdigest()}


def _b002_fingerprint(path: Path) -> str:
    """Match B002's path-free sampled source fingerprint algorithm."""
    try:
        before = path.stat()
        size = int(before.st_size)
        digest = hashlib.sha256()
        digest.update(f"{size}:{before.st_mtime_ns}:{getattr(before, 'st_ino', 0)}".encode("ascii"))
        width = 65536
        offsets = sorted(set((0, max(0, size // 2 - width // 2), max(0, size - width))))
        with path.open("rb") as handle:
            for offset in offsets:
                handle.seek(offset)
                chunk = handle.read(width)
                digest.update(offset.to_bytes(8, "big", signed=False))
                digest.update(len(chunk).to_bytes(8, "big", signed=False))
                digest.update(chunk)
        after = path.stat()
    except OSError as exc:
        raise ReviewError("SOURCE_UNREADABLE") from exc
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ReviewError("SOURCE_CHANGED_DURING_CHECK")
    return digest.hexdigest()


def capture_before_run(plan: object) -> BeforeRunSnapshot:
    """Capture source and planned destination facts immediately before B002 run_batch."""
    try:
        source = Path(getattr(plan, "source"))
        output_dir = Path(getattr(plan, "output_dir")).resolve(strict=True)
        segments = getattr(plan, "segments")
    except (AttributeError, OSError, TypeError, ValueError) as exc:
        raise ReviewError("BATCH_PLAN_INVALID") from exc
    if not isinstance(segments, list) or not segments or len(segments) > MAX_SEGMENTS:
        raise ReviewError("BATCH_PLAN_INVALID")
    source_data = _file_snapshot(source)
    if source_data is None:
        raise ReviewError("SOURCE_UNREADABLE")
    output_facts: dict[str, Mapping[str, object] | None] = {}
    for item in segments:
        if not isinstance(item, Mapping):
            raise ReviewError("BATCH_PLAN_INVALID")
        segment_id = item.get("segment_id")
        output_name = item.get("output_name")
        if not isinstance(segment_id, str) or not isinstance(output_name, str):
            raise ReviewError("BATCH_PLAN_INVALID")
        destination = _safe_destination(output_dir, output_name)
        output_facts[segment_id] = _file_snapshot(destination)
    return BeforeRunSnapshot(_b002_fingerprint(source), int(source_data["size_bytes"]), output_facts)


def _safe_destination(parent: Path, name: str) -> Path:
    if not isinstance(name, str) or not name or name in (".", "..") or not _SAFE_OUTPUT.fullmatch(name):
        raise ReviewError("OUTPUT_NAME_INVALID")
    candidate = Path(name)
    if candidate.is_absolute() or candidate.name != name or "/" in name or "\\" in name:
        raise ReviewError("OUTPUT_NAME_INVALID")
    resolved_parent = parent.resolve(strict=True)
    try:
        resolved = (resolved_parent / name).resolve(strict=False)
    except OSError as exc:
        raise ReviewError("OUTPUT_PATH_INVALID") from exc
    if resolved.parent != resolved_parent:
        raise ReviewError("OUTPUT_PATH_INVALID")
    return resolved_parent / name


def _read_journal(path: Path) -> dict[str, object]:
    if path.is_symlink():
        raise ReviewError("JOURNAL_SYMLINK_REFUSED")
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_file() or resolved.stat().st_size > MAX_JOURNAL_BYTES:
            raise ReviewError("JOURNAL_SIZE_OR_TYPE_INVALID")
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except ReviewError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise ReviewError("JOURNAL_INVALID") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != JOURNAL_SCHEMA:
        raise ReviewError("JOURNAL_SCHEMA_INVALID")
    records = payload.get("segments")
    if not isinstance(records, list) or not records or len(records) > MAX_SEGMENTS:
        raise ReviewError("JOURNAL_SEGMENTS_INVALID")
    metadata = payload.get("source_metadata")
    if not isinstance(metadata, dict):
        raise ReviewError("JOURNAL_METADATA_INVALID")
    source_duration = _integer(metadata.get("duration_ms"), minimum=1)
    source_size = _integer(metadata.get("size_bytes"), minimum=1)
    batch_id = payload.get("batch_id")
    fingerprint = payload.get("source_fingerprint")
    if source_duration is None or source_size is None:
        raise ReviewError("JOURNAL_METADATA_INVALID")
    if not isinstance(batch_id, str) or not _SEGMENT_ID.fullmatch(batch_id):
        raise ReviewError("JOURNAL_BATCH_ID_INVALID")
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise ReviewError("JOURNAL_FINGERPRINT_INVALID")
    seen: set[str] = set()
    seen_names: set[str] = set()
    seen_ranges: set[tuple[int, int]] = set()
    for record in records:
        if not isinstance(record, dict):
            raise ReviewError("JOURNAL_RECORD_INVALID")
        segment_id = record.get("segment_id")
        state = record.get("state")
        duration = _segment_duration(record)
        name = record.get("output_name")
        start_ms = record.get("start_ms")
        end_ms = record.get("end_ms")
        if not isinstance(segment_id, str) or not _SEGMENT_ID.fullmatch(segment_id) or segment_id in seen:
            raise ReviewError("JOURNAL_RECORD_INVALID")
        if state not in _ALLOWED_STATES or duration is None:
            raise ReviewError("JOURNAL_RECORD_INVALID")
        if end_ms > source_duration:
            raise ReviewError("JOURNAL_RECORD_INVALID")
        interval = (start_ms, end_ms)
        if interval in seen_ranges:
            raise ReviewError("JOURNAL_RECORD_DUPLICATE")
        safe = _safe_destination(resolved.parent, name if isinstance(name, str) else "")
        folded_name = safe.name.casefold()
        if folded_name in seen_names:
            raise ReviewError("JOURNAL_OUTPUT_DUPLICATE")
        seen.add(segment_id)
        seen_names.add(folded_name)
        seen_ranges.add(interval)
    return payload


def _probe_media(ffprobe: Path | str, path: Path) -> dict[str, object]:
    binary = Path(ffprobe)
    if binary.is_symlink() or not binary.is_file():
        raise ReviewError("FFPROBE_UNAVAILABLE")
    if path.is_symlink() or not path.is_file():
        raise ReviewError("OUTPUT_MISSING")
    command = [
        str(binary), "-v", "error", "-show_entries",
        "format=duration,size:stream=codec_type,codec_name,width,height,avg_frame_rate",
        "-of", "json", str(path),
    ]
    try:
        completed = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            shell=False, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReviewError("FFPROBE_FAILED") from exc
    if completed.returncode != 0:
        raise ReviewError("FFPROBE_FAILED")
    try:
        payload = json.loads(completed.stdout.decode("utf-8", "strict"))
        fmt = payload.get("format", {})
        duration = float(fmt.get("duration"))
        streams = payload.get("streams", [])
    except (AttributeError, TypeError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise ReviewError("FFPROBE_INVALID_OUTPUT") from exc
    if not math.isfinite(duration) or duration <= 0 or not isinstance(streams, list):
        raise ReviewError("FFPROBE_INVALID_OUTPUT")
    video = next((item for item in streams if isinstance(item, dict) and item.get("codec_type") == "video"), None)
    if not isinstance(video, dict) or not isinstance(video.get("codec_name"), str):
        raise ReviewError("VIDEO_STREAM_MISSING")
    audios = [item for item in streams if isinstance(item, dict) and item.get("codec_type") == "audio"]
    audio_codecs = [str(item.get("codec_name", "")) for item in audios]
    rate_text = str(video.get("avg_frame_rate", ""))
    fps: float | None = None
    try:
        numerator, denominator = rate_text.split("/", 1)
        denominator_value = float(denominator)
        candidate_fps = float(numerator) / denominator_value if denominator_value else 0
        if math.isfinite(candidate_fps) and candidate_fps > 0:
            fps = round(candidate_fps, 3)
    except (ValueError, ZeroDivisionError):
        pass
    return {
        "size_bytes": int(path.stat().st_size),
        "duration_ms": round(duration * 1000),
        "video_codec": str(video["codec_name"]),
        "audio_codecs": audio_codecs,
        "width": int(video.get("width", 0) or 0),
        "height": int(video.get("height", 0) or 0),
        "fps": fps,
        "extension": path.suffix.lower()[:13],
    }


def _record_matches(record: Mapping[str, object], media: Mapping[str, object]) -> bool:
    try:
        expected_audio = record.get("audio_codecs", [])
        if not isinstance(expected_audio, list):
            return False
        return (
            int(record.get("output_bytes", -1)) == int(media["size_bytes"])
            and abs(int(record.get("actual_duration_ms", -1)) - int(media["duration_ms"])) <= 1
            and str(record.get("video_codec")) == str(media["video_codec"])
            and [str(value) for value in expected_audio] == list(media["audio_codecs"])
            and int(record.get("width", -1)) == int(media["width"])
            and int(record.get("height", -1)) == int(media["height"])
        )
    except (TypeError, ValueError, KeyError):
        return False


def inspect_batch_result(
    source_path: Path | str,
    journal_path: Path | str,
    *,
    ffprobe: Path | str | None,
    result: Mapping[str, object] | None = None,
    before_run: BeforeRunSnapshot | None = None,
) -> dict[str, object]:
    """Read and verify B002 schema-1 journal and its completed output files.

    The function is read-only. It invokes FFprobe only, never FFmpeg, and returns
    local-detail data plus a separately sanitized anonymous report.
    """
    journal_file = Path(journal_path)
    journal = _read_journal(journal_file)
    output_dir = journal_file.resolve(strict=True).parent
    records = journal["segments"]
    assert isinstance(records, list)
    source = Path(source_path)
    source_status = "UNKNOWN"
    source_size = _integer(journal.get("source_metadata", {}).get("size_bytes")) if isinstance(journal.get("source_metadata"), dict) else None
    source_fingerprint = journal.get("source_fingerprint")
    try:
        current_fingerprint = _b002_fingerprint(source)
        source_status = "PASS" if isinstance(source_fingerprint, str) and current_fingerprint == source_fingerprint else "FAIL"
    except ReviewError:
        source_status = "FAIL"

    baseline_outputs = before_run.outputs if before_run is not None else None
    baseline_match = before_run is not None and before_run.source_fingerprint == source_fingerprint
    source_status = "FAIL" if before_run is not None and not baseline_match else source_status
    protection_status = "UNKNOWN" if before_run is None else ("PASS" if baseline_match else "FAIL")
    output_records: list[dict[str, object]] = []
    media_by_id: dict[str, dict[str, object]] = {}
    found_files = 0
    generated_bytes = 0
    generated_count = 0
    missing_count = 0
    untracked_count = 0
    probe_failures = 0
    output_protection_fail = False

    for record in records:
        assert isinstance(record, dict)
        segment_id = str(record["segment_id"])
        state = str(record["state"])
        name = str(record["output_name"])
        destination = _safe_destination(output_dir, name)
        before_fact = baseline_outputs.get(segment_id) if baseline_outputs is not None else None
        try:
            after_fact = _file_snapshot(destination)
        except ReviewError:
            after_fact = None
            output_protection_fail = True
        existed_before = before_fact is not None if baseline_outputs is not None else False
        exists_now = after_fact is not None
        if existed_before:
            if after_fact != before_fact:
                output_protection_fail = True
        elif state != "SUCCESS" and exists_now:
            untracked_count += 1
        if state == "SUCCESS":
            if existed_before:
                output_protection_fail = True
            if not exists_now:
                missing_count += 1
                output_records.append({"segment_id": segment_id, "output_name": name, "state": "MISSING"})
                continue
            found_files += 1
            stat_size = int(after_fact["size_bytes"]) if after_fact else 0
            generated_bytes += stat_size
            generated_count += 1
            if ffprobe is None:
                output_records.append({"segment_id": segment_id, "output_name": name, "state": "PROBE_UNKNOWN",
                                       "size_bytes": stat_size})
                continue
            try:
                media = _probe_media(ffprobe, destination)
                media_by_id[segment_id] = media
                match = _record_matches(record, media)
                if not match:
                    probe_failures += 1
                output_records.append({
                    "segment_id": segment_id, "output_name": name,
                    "state": "PASS" if match else "MISMATCH", **media,
                    "requested_duration_ms": int(record["end_ms"]) - int(record["start_ms"]),
                    "duration_delta_ms": int(media["duration_ms"]) - (int(record["end_ms"]) - int(record["start_ms"])),
                    "duration_delta_vs_journal_ms": int(media["duration_ms"]) - int(record.get("actual_duration_ms", 0)),
                })
            except ReviewError as exc:
                probe_failures += 1
                output_records.append({"segment_id": segment_id, "output_name": name, "state": "PROBE_FAILED",
                                       "reason_code": exc.code, "size_bytes": stat_size})
        elif exists_now and not existed_before:
            # A non-success file is never counted as a completed generated output.
            output_records.append({"segment_id": segment_id, "output_name": name, "state": "UNEXPECTED_FILE",
                                   "size_bytes": int(after_fact["size_bytes"]) if after_fact else 0})

    if before_run is not None:
        if output_protection_fail:
            protection_status = "FAIL"
        else:
            # Existing destination snapshots must remain byte-sample/mtime/size identical.
            protection_status = "PASS"

    result_consistency = "NOT_PROVIDED"
    if result is not None:
        result_segments = result.get("segments")
        if not isinstance(result_segments, list) or len(result_segments) != len(records):
            result_consistency = "FAIL"
        else:
            indexed = {str(item.get("segment_id")): item for item in result_segments if isinstance(item, dict)}
            result_consistency = "PASS"
            for record in records:
                candidate = indexed.get(str(record["segment_id"]))
                if candidate is None or candidate.get("state") != record.get("state") or candidate.get("output_name") != record.get("output_name"):
                    result_consistency = "FAIL"
                    break
        if result_consistency == "PASS":
            expected_completed = sum(1 for record in records if record.get("state") in ("SUCCESS", "FAILED", "CANCELLED"))
            if (
                result.get("total_count") != len(records)
                or result.get("completed_count") != expected_completed
                or result.get("state") != journal.get("state")
            ):
                result_consistency = "FAIL"
        if result_consistency == "PASS":
            for record in records:
                candidate = indexed[str(record["segment_id"])]
                for field in (
                    "output_bytes", "actual_duration_ms", "duration_delta_ms",
                    "video_codec", "audio_codecs", "width", "height",
                ):
                    if candidate.get(field) != record.get(field):
                        result_consistency = "FAIL"
                        break
                if result_consistency == "FAIL":
                    break

    states = [str(record["state"]) for record in records]
    planned_count = len(records)
    success_count = states.count("SUCCESS")
    failed_count = states.count("FAILED")
    cancelled_count = states.count("CANCELLED")
    pending_count = states.count("PENDING") + states.count("RUNNING") + states.count("PREPARED")
    completed_journal_count = success_count + failed_count + cancelled_count
    counts_ok = journal.get("total_count") == planned_count and journal.get("completed_count") == completed_journal_count
    journal_status = "PASS" if counts_ok else "FAIL"
    integrity_fail = (
        source_status == "FAIL" or protection_status == "FAIL" or
        missing_count > 0 or untracked_count > 0 or probe_failures > 0 or
        result_consistency == "FAIL" or journal_status == "FAIL"
    )
    if integrity_fail:
        inspection_status = "FAIL"
    elif pending_count or failed_count or cancelled_count or success_count != planned_count:
        inspection_status = "PARTIAL"
    elif ffprobe is None or result_consistency == "NOT_PROVIDED" or protection_status == "UNKNOWN":
        inspection_status = "UNKNOWN"
    else:
        inspection_status = "PASS"

    # Disk growth is measured from present successful-output files, even if probing failed.
    actual_bytes = generated_bytes
    source_size_actual = before_run.source_size_bytes if before_run is not None else source_size
    hypothetical_delta = source_size_actual - actual_bytes if source_size_actual is not None else None
    summary = (
        f"検品 {inspection_status}: 予定{planned_count} / 成功{success_count} / "
        f"失敗{failed_count} / 取消{cancelled_count} / 保留{pending_count}。"
        f"生成出力 {generated_count}件、{actual_bytes} bytes。"
        "元動画は保持され、削除操作はありません。無劣化ストリームコピーはキーフレーム境界に従い、"
        "指定尺どおりのフレーム精度を保証しません。"
    )
    inspection = {
        "inspection_status": inspection_status,
        "batch_id": str(journal.get("batch_id", "")),
        "journal_state": str(journal.get("state", "UNKNOWN")),
        "planned_count": planned_count,
        "success_count": success_count,
        "failed_count": failed_count,
        "cancelled_count": cancelled_count,
        "pending_count": pending_count,
        "actual_completed_output_count": generated_count,
        "present_success_output_count": found_files,
        "missing_output_count": missing_count,
        "unexpected_output_count": untracked_count,
        "output_bytes": actual_bytes,
        "estimated_bytes_are_not_actual": True,
        "source_unchanged": source_status,
        "existing_output_protection": protection_status,
        "result_journal_consistency": result_consistency,
        "journal_count_consistency": journal_status,
        "probe_status": "FAIL" if probe_failures else ("UNKNOWN" if ffprobe is None else "PASS"),
        "hypothetical_net_bytes_if_human_later_removes_source": hypothetical_delta,
        "source_deleted": False,
        "outputs": output_records,
        "summary_ja": summary,
    }
    inspection["anonymous_report"] = make_anonymous_report(inspection)
    return inspection


def make_anonymous_report(inspection: Mapping[str, object]) -> dict[str, object]:
    """Return only aggregate states and allowlisted media metadata; no names or paths."""
    outputs = inspection.get("outputs", [])
    media: list[dict[str, object]] = []
    if isinstance(outputs, list):
        for item in outputs:
            if not isinstance(item, Mapping) or item.get("state") != "PASS":
                continue
            ext = item.get("extension")
            if not isinstance(ext, str) or not re.fullmatch(r"\.[A-Za-z0-9]{1,12}", ext):
                ext = None
            codecs: list[str] = []
            for value in [item.get("video_codec"), *(item.get("audio_codecs", []) if isinstance(item.get("audio_codecs"), list) else [])]:
                if isinstance(value, str) and _SAFE_CODEC.fullmatch(value):
                    codecs.append(value)
            media.append({
                "extension": ext,
                "size_bytes": _integer(item.get("size_bytes")),
                "duration_ms": _integer(item.get("duration_ms")),
                "width": _integer(item.get("width")),
                "height": _integer(item.get("height")),
                "fps": item.get("fps") if isinstance(item.get("fps"), (int, float)) and math.isfinite(float(item.get("fps"))) else None,
                "codecs": codecs,
            })
    return {
        "report_schema": 1,
        "inspection_status": inspection.get("inspection_status"),
        "planned_count": inspection.get("planned_count"),
        "success_count": inspection.get("success_count"),
        "failed_count": inspection.get("failed_count"),
        "cancelled_count": inspection.get("cancelled_count"),
        "pending_count": inspection.get("pending_count"),
        "actual_completed_output_count": inspection.get("actual_completed_output_count"),
        "output_bytes": inspection.get("output_bytes"),
        "source_unchanged": inspection.get("source_unchanged"),
        "existing_output_protection": inspection.get("existing_output_protection"),
        "journal_count_consistency": inspection.get("journal_count_consistency"),
        "result_journal_consistency": inspection.get("result_journal_consistency"),
        "media": media,
        "source_deleted": False,
        "space_note": "Output bytes are added while source is retained. Any source/output delta is hypothetical and requires a later Human decision.",
        "accuracy_note": "Stream-copy boundaries depend on keyframes; frame-exact duration is not guaranteed.",
    }


__all__ = [
    "BeforeRunSnapshot", "CapacityEstimate", "ReviewError", "capture_before_run",
    "estimate_capacity", "inspect_batch_result", "make_anonymous_report",
]
