"""Path-free cut-plan storage, validation, preview, and B002 adapter.

Loading and previewing are pure local operations: they do not probe media or invoke
FFmpeg/ffprobe. Actual source selection is required separately by prepare_b002_batch.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import threading
import uuid
from typing import Iterable, Mapping, Sequence


SCHEMA_VERSION = 1
PLAN_VERSION = "1.0"
MAX_PLAN_BYTES = 256 * 1024
MAX_SEGMENTS = 500
MAX_TIME_MS = (1 << 53) - 1
MAX_EXISTING_OUTPUT_NAMES = 100_000
_SEGMENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SAFE_DISPLAY = re.compile(r"^[\w \-\u3000]{1,48}$", re.UNICODE)
_BAD_PLAN_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')


class CutPlanError(ValueError):
    """Stable validation/storage error code suitable for GUI display."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class PlanSegment:
    segment_id: str
    start_ms: int
    end_ms: int
    order: int
    display_name: str | None = None


@dataclass(frozen=True)
class CutPlan:
    segments: tuple[PlanSegment, ...]
    schema_version: int = SCHEMA_VERSION
    plan_version: str = PLAN_VERSION


def _strict_int(value: object, code: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CutPlanError(code)
    return value


def _safe_display_name(value: object) -> str:
    if not isinstance(value, str) or not _SAFE_DISPLAY.fullmatch(value):
        raise CutPlanError("DISPLAY_NAME_INVALID")
    if value != value.strip() or value.startswith("\u3000") or value.endswith("\u3000"):
        raise CutPlanError("DISPLAY_NAME_INVALID")
    return value


def _raw_document(value: CutPlan | Mapping[str, object]) -> Mapping[str, object]:
    if isinstance(value, CutPlan):
        return {
            "schemaVersion": value.schema_version,
            "planVersion": value.plan_version,
            "segments": [
                {
                    "segmentId": item.segment_id,
                    "startMs": item.start_ms,
                    "endMs": item.end_ms,
                    "order": item.order,
                    **({"displayName": item.display_name} if item.display_name is not None else {}),
                }
                for item in value.segments
            ],
        }
    if isinstance(value, Mapping):
        return value
    raise CutPlanError("PLAN_DOCUMENT_INVALID")


def validate_plan(value: CutPlan | Mapping[str, object]) -> CutPlan:
    """Validate a plan and return a normalized, order-sorted immutable model.

    Exact duplicate intervals are retained so preview can warn about them.
    B002's prepare_batch rejects those intervals before any cut starts.
    """
    document = _raw_document(value)
    allowed = {"schemaVersion", "planVersion", "segments"}
    if set(document) - allowed:
        raise CutPlanError("PLAN_FIELD_UNKNOWN")
    if set(document) != allowed:
        raise CutPlanError("PLAN_FIELD_MISSING")

    schema = _strict_int(document.get("schemaVersion"), "SCHEMA_VERSION_INVALID")
    if schema != SCHEMA_VERSION:
        raise CutPlanError("SCHEMA_VERSION_UNSUPPORTED")
    version = document.get("planVersion")
    if not isinstance(version, str) or version != PLAN_VERSION:
        raise CutPlanError("PLAN_VERSION_UNSUPPORTED")

    raw_segments = document.get("segments")
    if not isinstance(raw_segments, (list, tuple)):
        raise CutPlanError("SEGMENTS_INVALID")
    if not 1 <= len(raw_segments) <= MAX_SEGMENTS:
        raise CutPlanError("SEGMENT_COUNT_INVALID")

    allowed_segment = {"segmentId", "startMs", "endMs", "order", "displayName"}
    required_segment = {"segmentId", "startMs", "endMs", "order"}
    ids: set[str] = set()
    orders: set[int] = set()
    result: list[PlanSegment] = []
    for raw in raw_segments:
        if not isinstance(raw, Mapping):
            raise CutPlanError("SEGMENT_INVALID")
        keys = set(raw)
        if keys - allowed_segment:
            raise CutPlanError("SEGMENT_FIELD_UNKNOWN")
        if not required_segment.issubset(keys):
            raise CutPlanError("SEGMENT_FIELD_MISSING")

        segment_id = raw.get("segmentId")
        if not isinstance(segment_id, str) or not _SEGMENT_ID.fullmatch(segment_id):
            raise CutPlanError("SEGMENT_ID_INVALID")
        if segment_id in ids:
            raise CutPlanError("SEGMENT_ID_DUPLICATE")
        ids.add(segment_id)

        start_ms = _strict_int(raw.get("startMs"), "SEGMENT_TIME_INVALID")
        end_ms = _strict_int(raw.get("endMs"), "SEGMENT_TIME_INVALID")
        order = _strict_int(raw.get("order"), "SEGMENT_ORDER_INVALID")
        if not 0 <= start_ms <= MAX_TIME_MS or not 0 <= end_ms <= MAX_TIME_MS:
            raise CutPlanError("SEGMENT_TIME_INVALID")
        if end_ms <= start_ms:
            raise CutPlanError("SEGMENT_RANGE_INVALID")
        if not 1 <= order <= MAX_SEGMENTS or order in orders:
            raise CutPlanError("SEGMENT_ORDER_INVALID")
        orders.add(order)

        display_name = None
        if "displayName" in raw:
            display_name = _safe_display_name(raw["displayName"])
        result.append(PlanSegment(segment_id, start_ms, end_ms, order, display_name))

    if orders != set(range(1, len(result) + 1)):
        raise CutPlanError("SEGMENT_ORDER_INVALID")
    result.sort(key=lambda item: item.order)
    return CutPlan(tuple(result), schema, version)


def new_plan(segments: Iterable[PlanSegment | Mapping[str, object]]) -> CutPlan:
    """Build a version-1 plan from GUI rows or JSON-shaped segment mappings."""
    raw_segments = []
    for item in segments:
        if len(raw_segments) >= MAX_SEGMENTS:
            raise CutPlanError("SEGMENT_COUNT_INVALID")
        if isinstance(item, PlanSegment):
            raw_segments.append({
                "segmentId": item.segment_id,
                "startMs": item.start_ms,
                "endMs": item.end_ms,
                "order": item.order,
                **({"displayName": item.display_name} if item.display_name is not None else {}),
            })
        elif isinstance(item, Mapping):
            raw_segments.append(dict(item))
        else:
            raise CutPlanError("SEGMENT_INVALID")
    return validate_plan({
        "schemaVersion": SCHEMA_VERSION,
        "planVersion": PLAN_VERSION,
        "segments": raw_segments,
    })


def _document_for(plan: CutPlan) -> dict[str, object]:
    normalized = validate_plan(plan)
    segments: list[dict[str, object]] = []
    for item in normalized.segments:
        row: dict[str, object] = {
            "segmentId": item.segment_id,
            "startMs": item.start_ms,
            "endMs": item.end_ms,
            "order": item.order,
        }
        if item.display_name is not None:
            row["displayName"] = item.display_name
        segments.append(row)
    return {
        "schemaVersion": normalized.schema_version,
        "planVersion": normalized.plan_version,
        "segments": segments,
    }


def _plan_path(value: Path | str) -> tuple[Path, Path]:
    try:
        raw = Path(value)
    except (TypeError, ValueError, OSError) as exc:
        raise CutPlanError("PLAN_PATH_INVALID") from exc
    if raw.is_symlink():
        raise CutPlanError("PLAN_PATH_SYMLINK")
    name = raw.name
    if (
        not name
        or len(name) > 128
        or _BAD_PLAN_FILENAME.search(name)
        or name.endswith((".", " "))
        or raw.suffix.casefold() != ".json"
    ):
        raise CutPlanError("PLAN_PATH_INVALID")
    if raw.stem.casefold() in {
        "con", "prn", "aux", "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }:
        raise CutPlanError("PLAN_PATH_INVALID")
    try:
        parent = raw.parent.resolve(strict=True)
    except (OSError, ValueError) as exc:
        raise CutPlanError("PLAN_DIRECTORY_MISSING") from exc
    if not parent.is_dir():
        raise CutPlanError("PLAN_DIRECTORY_INVALID")
    destination = parent / name
    if destination.is_symlink():
        raise CutPlanError("PLAN_PATH_SYMLINK")
    return destination, parent


def _json_bytes(plan: CutPlan) -> bytes:
    try:
        text = json.dumps(
            _document_for(plan), ensure_ascii=False, indent=2, sort_keys=True,
            allow_nan=False,
        ) + "\n"
        payload = text.encode("utf-8", "strict")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise CutPlanError("PLAN_SERIALIZATION_FAILED") from exc
    if len(payload) > MAX_PLAN_BYTES:
        raise CutPlanError("PLAN_TOO_LARGE")
    return payload


def save_plan(plan: CutPlan | Mapping[str, object], path: Path | str) -> Path:
    """Atomically create a new JSON plan. Existing plans are never replaced."""
    normalized = validate_plan(plan)
    destination, parent = _plan_path(path)
    try:
        for sibling in parent.iterdir():
            if sibling.name.casefold() == destination.name.casefold():
                raise CutPlanError("PLAN_FILE_EXISTS")
    except OSError as exc:
        raise CutPlanError("PLAN_DIRECTORY_READ_FAILED") from exc

    payload = _json_bytes(normalized)
    temporary = parent / ("." + destination.stem + "." + uuid.uuid4().hex + ".tmp")
    descriptor: int | None = None
    try:
        descriptor = os.open(
            str(temporary), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
        )
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = None
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            # Same-directory hard-link is atomic and fails if destination exists.
            os.link(temporary, destination)
        except FileExistsError as exc:
            raise CutPlanError("PLAN_FILE_EXISTS") from exc
        except OSError as exc:
            raise CutPlanError("PLAN_ATOMIC_COMMIT_UNAVAILABLE") from exc
        return destination
    except CutPlanError:
        raise
    except OSError as exc:
        raise CutPlanError("PLAN_SAVE_FAILED") from exc
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            # A leftover hidden temp is never treated as a valid .json plan.
            pass


def _reject_constant(value: str) -> object:
    raise CutPlanError("JSON_NONFINITE_VALUE")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise CutPlanError("JSON_DUPLICATE_KEY")
        result[key] = value
    return result


def load_plan(path: Path | str) -> CutPlan:
    """Read and validate a bounded UTF-8 plan; never probes media or runs commands."""
    source, _ = _plan_path(path)
    if source.is_symlink() or not source.is_file():
        raise CutPlanError("PLAN_FILE_NOT_FOUND")
    try:
        if source.stat().st_size > MAX_PLAN_BYTES:
            raise CutPlanError("PLAN_FILE_TOO_LARGE")
        with source.open("rb") as handle:
            payload = handle.read(MAX_PLAN_BYTES + 1)
    except CutPlanError:
        raise
    except OSError as exc:
        raise CutPlanError("PLAN_FILE_READ_FAILED") from exc
    if len(payload) > MAX_PLAN_BYTES:
        raise CutPlanError("PLAN_FILE_TOO_LARGE")
    try:
        text = payload.decode("utf-8", "strict")
        document = json.loads(
            text, object_pairs_hook=_unique_object, parse_constant=_reject_constant
        )
    except CutPlanError:
        raise
    except (UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise CutPlanError("PLAN_JSON_INVALID") from exc
    if not isinstance(document, dict):
        raise CutPlanError("PLAN_DOCUMENT_INVALID")
    return validate_plan(document)


def _validate_duration(duration_ms: int | None) -> int | None:
    if duration_ms is None:
        return None
    value = _strict_int(duration_ms, "SOURCE_DURATION_INVALID")
    if value <= 0 or value > MAX_TIME_MS:
        raise CutPlanError("SOURCE_DURATION_INVALID")
    return value


def preview_plan(
    plan: CutPlan | Mapping[str, object],
    *,
    source_duration_ms: int | None = None,
    existing_output_names: Iterable[str] | None = None,
    output_suffix: str = ".mp4",
) -> dict[str, object]:
    """Return a local-only preview. No media probe, FFmpeg, or filesystem writes."""
    normalized = validate_plan(plan)
    duration_limit = _validate_duration(source_duration_ms)
    if not isinstance(output_suffix, str) or not re.fullmatch(
        r"\.[A-Za-z0-9]{1,12}", output_suffix
    ):
        raise CutPlanError("OUTPUT_SUFFIX_INVALID")

    existing: set[str] | None = None
    if existing_output_names is not None:
        if isinstance(existing_output_names, (str, bytes)):
            raise CutPlanError("OUTPUT_NAME_INVALID")
        existing = set()
        for index, name in enumerate(existing_output_names, 1):
            if index > MAX_EXISTING_OUTPUT_NAMES:
                raise CutPlanError("OUTPUT_SCAN_LIMIT_EXCEEDED")
            if not isinstance(name, str):
                raise CutPlanError("OUTPUT_NAME_INVALID")
            existing.add(name.casefold())

    rows: list[dict[str, object]] = []
    warnings: list[dict[str, object]] = []
    total_ms = 0
    ordered = normalized.segments
    for index, item in enumerate(ordered, 1):
        requested_ms = item.end_ms - item.start_ms
        total_ms += requested_ms
        previous = ordered[:index - 1]
        overlaps = [
            other.segment_id for other in previous
            if item.start_ms < other.end_ms and other.start_ms < item.end_ms
        ]
        exact_duplicates = [
            other.segment_id for other in previous
            if (item.start_ms, item.end_ms) == (other.start_ms, other.end_ms)
        ]
        output_name = "clip_{:03d}{}".format(index, output_suffix)
        if duration_limit is None:
            range_status = "UNKNOWN_SOURCE_DURATION"
        elif item.end_ms > duration_limit:
            range_status = "OUT_OF_RANGE"
            warnings.append({
                "code": "RANGE_OUTSIDE_SOURCE",
                "segment_id": item.segment_id,
                "end_ms": item.end_ms,
                "source_duration_ms": duration_limit,
            })
        else:
            range_status = "IN_RANGE"

        for other_id in exact_duplicates:
            warnings.append({
                "code": "DUPLICATE_INTERVAL",
                "segment_ids": [other_id, item.segment_id],
            })
        for other_id in overlaps:
            warnings.append({
                "code": "OVERLAP",
                "segment_ids": [other_id, item.segment_id],
            })

        collision = None if existing is None else output_name.casefold() in existing
        if collision:
            warnings.append({
                "code": "OUTPUT_COLLISION",
                "segment_id": item.segment_id,
                "output_name": output_name,
            })
        row: dict[str, object] = {
            "segment_id": item.segment_id,
            "order": item.order,
            "start_ms": item.start_ms,
            "end_ms": item.end_ms,
            "requested_duration_ms": requested_ms,
            "display_name": item.display_name,
            "overlaps_with": overlaps,
            "duplicate_interval_with": exact_duplicates,
            "range_status": range_status,
            "output_name": output_name,
            "output_collision": collision,
        }
        rows.append(row)

    if existing is None:
        collision_status = "NOT_CHECKED"
    elif any(row["output_collision"] for row in rows):
        collision_status = "COLLISIONS"
    else:
        collision_status = "CLEAR"

    return {
        "schema_version": normalized.schema_version,
        "plan_version": normalized.plan_version,
        "segment_count": len(rows),
        "total_requested_ms": total_ms,
        "segments": rows,
        "warnings": warnings,
        "warning_count": len(warnings),
        "output_collision_status": collision_status,
        "accuracy_note": (
            "B002 FFmpeg stream copy is keyframe-aligned; requested boundaries "
            "and exact cut duration are not guaranteed."
        ),
        "ffmpeg_invoked": False,
        "media_probe_invoked": False,
    }


def to_b002_requests(plan: CutPlan | Mapping[str, object]) -> list[object]:
    """Convert ordered integer milliseconds to B002 SegmentRequest seconds."""
    normalized = validate_plan(plan)
    try:
        from batch_lossless_cutter import SegmentRequest
    except ImportError as exc:
        raise CutPlanError("B002_API_UNAVAILABLE") from exc
    return [
        SegmentRequest(
            item.segment_id,
            item.start_ms / 1000.0,
            item.end_ms / 1000.0,
            None,
        )
        for item in normalized.segments
    ]


def prepare_b002_batch(
    plan: CutPlan | Mapping[str, object],
    *,
    source: Path | str,
    output_dir: Path | str,
    ffmpeg: Path | str,
    ffprobe: Path | str,
    runner: object | None = None,
) -> object:
    """Prepare B002 only after the caller has confirmed the preview and source."""
    requests = to_b002_requests(plan)
    try:
        from batch_lossless_cutter import prepare_batch
    except ImportError as exc:
        raise CutPlanError("B002_API_UNAVAILABLE") from exc
    return prepare_batch(
        source,
        output_dir,
        requests,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        runner=runner,
    )


__all__ = [
    "CutPlan",
    "CutPlanError",
    "PlanSegment",
    "SCHEMA_VERSION",
    "PLAN_VERSION",
    "MAX_PLAN_BYTES",
    "MAX_SEGMENTS",
    "new_plan",
    "validate_plan",
    "save_plan",
    "load_plan",
    "preview_plan",
    "to_b002_requests",
    "prepare_b002_batch",
]
