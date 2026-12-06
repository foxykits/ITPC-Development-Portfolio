"""The single Codex/Agent final-completion sound path.

This helper is intentionally separate from the Tk application feature layer.
The application has no success-notification sound.  A final sound is eligible
only after the caller has completed all implementation and verification gates.
There is no alternate sound path when the approved WAV is unavailable.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
from typing import Callable


APPROVED_COMPLETION_SOUND_SHA256 = (
    "0823C3A6D1DA75F32B8D589197501327A768D505636E636BBA6902AF9EE5C270"
)
FORMAL_COMPLETION_SOUND_RELATIVE_PATH = Path("assets") / "sounds" / "codex_complete.wav"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
FORMAL_COMPLETION_SOUND_PATH = PROJECT_ROOT / FORMAL_COMPLETION_SOUND_RELATIVE_PATH


@dataclass(frozen=True)
class CompletionSoundAudit:
    path: Path
    exists: bool
    sha256: str | None
    expected_sha256: str

    @property
    def matches_approved(self) -> bool:
        return self.exists and self.sha256 == self.expected_sha256


def audit_formal_completion_sound(
    path: Path | None = None,
) -> CompletionSoundAudit:
    """Audit the registered WAV without playing it."""

    target = Path(path) if path is not None else FORMAL_COMPLETION_SOUND_PATH
    if not target.is_file():
        return CompletionSoundAudit(target, False, None, APPROVED_COMPLETION_SOUND_SHA256)
    try:
        digest = hashlib.sha256(target.read_bytes()).hexdigest().upper()
    except OSError:
        return CompletionSoundAudit(target, False, None, APPROVED_COMPLETION_SOUND_SHA256)
    return CompletionSoundAudit(target, True, digest, APPROVED_COMPLETION_SOUND_SHA256)


def play_formal_completion_sound(
    path: Path | None = None,
    *,
    player: Callable[[str], object] | None = None,
) -> bool:
    """Play the approved WAV synchronously, with no substitute on failure."""

    audit = audit_formal_completion_sound(path)
    if not audit.matches_approved:
        return False
    try:
        if player is not None:
            player(str(audit.path))
            return True
        if os.name != "nt":
            return False
        import winsound

        filename_flag = getattr(winsound, "SND_FILENAME", None)
        if filename_flag is None:
            return False
        # SND_SYNC is the documented zero-valued default on Windows.  Some
        # restricted/stub winsound providers omit the symbolic constant; do
        # not switch to async or any alternate notification path.
        sync_flag = getattr(winsound, "SND_SYNC", 0)
        winsound.PlaySound(str(audit.path), filename_flag | sync_flag)
        return True
    except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
        return False


class CompletionSoundOnce:
    """Per-completion-run guard preventing repeated playback."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.played = False

    def play(self, *, player: Callable[[str], object] | None = None) -> bool:
        if self.played:
            return False
        played = play_formal_completion_sound(self.path, player=player)
        if played:
            self.played = True
        return played


__all__ = [
    "APPROVED_COMPLETION_SOUND_SHA256",
    "CompletionSoundAudit",
    "CompletionSoundOnce",
    "FORMAL_COMPLETION_SOUND_PATH",
    "FORMAL_COMPLETION_SOUND_RELATIVE_PATH",
    "audit_formal_completion_sound",
    "play_formal_completion_sound",
]
