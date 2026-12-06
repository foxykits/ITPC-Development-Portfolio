"""Platform specific helpers for Windows integration."""

from __future__ import annotations

import os


def set_windows_app_user_model_id(app_id: str) -> bool:
    """Set the explicit Application User Model ID for the current process on Windows.

    This ensures that the taskbar groups and displays the application with its
    custom icon instead of grouping with generic python.exe.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(str(app_id))
        return True
    except (AttributeError, ImportError, OSError, TypeError):
        return False
