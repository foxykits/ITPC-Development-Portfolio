"""Safe boundary for future OS drag-and-drop backends.

The current Tkinter-only build deliberately does not install a native
IDropTarget or hand-written ctypes/OLE hook.  This module records that audit
result and gives the UI a stable seam for a vetted backend later.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Iterable


@dataclass(frozen=True)
class DropAudit:
    backend_name: str
    available: bool
    accepts_external_explorer: bool
    reason_code: str
    detail: str


class DropAdapter:
    """Interface for a future, separately audited drop implementation."""

    def audit(self) -> DropAudit:
        raise NotImplementedError

    def install(self, _widget: object, _on_targets: object) -> DropAudit:
        raise NotImplementedError


class TkinterSafeDropAdapter(DropAdapter):
    """Report Tkinter's safe capability without registering unsafe OS hooks."""

    def audit(self) -> DropAudit:
        return DropAudit(
            backend_name="Tkinter standard library",
            available=False,
            accepts_external_explorer=False,
            reason_code="DROP_BACKEND_UNAVAILABLE",
            detail=(
                "標準TkinterはExplorerからの外部dropを提供しないため、"
                "手書きctypes/OLEを登録せず、安全なフォルダ選択へフォールバックします。"
            ),
        )

    def install(self, _widget: object, _on_targets: object) -> DropAudit:
        """Do not bind an unverified native drop target."""

        return self.audit()


def normalize_dropped_targets(values: Iterable[str | os.PathLike[str]]) -> tuple[Path, ...]:
    """Normalize injected future-backend paths without reading their contents."""

    normalized: list[Path] = []
    seen: set[str] = set()
    for value in values:
        path = Path(os.fspath(value))
        key = os.path.normcase(os.path.normpath(os.fspath(path)))
        if key in seen:
            continue
        seen.add(key)
        normalized.append(path)
    return tuple(normalized)


__all__ = ["DropAdapter", "DropAudit", "TkinterSafeDropAdapter", "normalize_dropped_targets"]
