"""作業台フォルダツール V0.1.

The package deliberately uses only the Python standard library.  Windows
Explorer integration is isolated in :mod:`app.explorer_adapter` so the
workspace logic can be tested without touching a user's real Explorer
windows.
"""

from .constants import APP_NAME, APP_VERSION

__all__ = ["APP_NAME", "APP_VERSION"]
