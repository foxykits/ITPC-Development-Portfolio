"""Atomic, schema-versioned local configuration storage."""

from __future__ import annotations

from pathlib import Path
import json
import os
import tempfile
from typing import Any

from .constants import CONFIG_SCHEMA_VERSION, DEFAULT_CONFIG_PATH
from .models import WorkspaceConfig


class ConfigError(RuntimeError):
    """A fixed-code configuration failure safe to show in the UI."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


class ConfigStore:
    """Load and save only the local registration configuration."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else DEFAULT_CONFIG_PATH

    def load(self) -> WorkspaceConfig:
        if not self.path.exists():
            return WorkspaceConfig()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            del exc
            raise ConfigError("CONFIG_READ_FAILED") from None
        if not isinstance(raw, dict):
            raise ConfigError("CONFIG_READ_FAILED")
        if raw.get("schema_version") != CONFIG_SCHEMA_VERSION:
            raise ConfigError("CONFIG_SCHEMA_UNSUPPORTED")
        try:
            return WorkspaceConfig.from_dict(raw)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            del exc
            raise ConfigError("CONFIG_READ_FAILED") from None

    def save(self, config: WorkspaceConfig) -> None:
        """Write via a same-directory temporary file and atomic replacement."""

        try:
            config.validate()
            payload = config.to_dict(CONFIG_SCHEMA_VERSION)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    json.dump(payload, handle, ensure_ascii=False, indent=2)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_name, self.path)
            except BaseException:
                try:
                    Path(temp_name).unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        except ConfigError:
            raise
        except (OSError, TypeError, ValueError) as exc:
            del exc
            raise ConfigError("CONFIG_WRITE_FAILED") from None

    @staticmethod
    def empty() -> WorkspaceConfig:
        """Return an empty synthetic configuration without filesystem access."""

        return WorkspaceConfig()
