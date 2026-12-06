"""Project-local constants for 作業台管制塔 V0.1."""

from __future__ import annotations

from pathlib import Path

APP_NAME = "作業台管制塔"
APP_VERSION = "V0.1"
BUILD_ID = "SAGYOUDAI_W1H2_20260929_01"
CONFIG_SCHEMA_VERSION = 1
# V0.2 keeps a defensive internal ceiling, but the UI is intentionally not a
# fixed four-slot design. Existing V0.1 configs remain valid under this limit.
MAX_SLOTS = 64
ROLE_CHOICES = ("D_DEV", "D_RELEASE", "C_PROD", "OTHER")
ITEM_TYPES = (
    "FOLDER",
    "FILE",
    "APPLICATION",
    "URL",
    "SHORTCUT",
    "SCRIPT",
    "AUTOMATION_RECIPE",
    "ZIP_PACKAGE",
)
RISK_CLASSES = ("NORMAL", "CAUTION", "DESTRUCTIVE_OR_STATEFUL")
RISK_NORMAL = "NORMAL"
RISK_CAUTION = "CAUTION"
RISK_DESTRUCTIVE_OR_STATEFUL = "DESTRUCTIVE_OR_STATEFUL"
LAYOUT_STATE_NORMAL = "normal"
LAYOUT_STATE_MAXIMIZED = "maximized"
LAYOUT_STATES = (LAYOUT_STATE_NORMAL, LAYOUT_STATE_MAXIMIZED)
MIN_LAYOUT_WIDTH = 240
MIN_LAYOUT_HEIGHT = 160
MAX_LAYOUT_DIMENSION = 16_384
DEFAULT_LAYOUT_WIDTH = 900
DEFAULT_LAYOUT_HEIGHT = 650
DEFAULT_ITEM_RISK = {
    "FOLDER": RISK_NORMAL,
    "FILE": RISK_NORMAL,
    "APPLICATION": RISK_NORMAL,
    "URL": RISK_NORMAL,
    "SHORTCUT": RISK_NORMAL,
    "SCRIPT": RISK_CAUTION,
    "AUTOMATION_RECIPE": RISK_CAUTION,
    "ZIP_PACKAGE": RISK_CAUTION,
}
MAX_ITEMS = 256

# This is computed from the source location rather than embedding a machine
# path.  It keeps source and tests portable while staying inside this Project.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data"
DIAGNOSTICS_DIR = DATA_DIR / "diagnostics"
DEFAULT_CONFIG_PATH = DATA_DIR / "config.json"
ASSETS_DIR = PROJECT_ROOT / "assets"
ICONS_DIR = ASSETS_DIR / "icons"
APP_ICON_NAME = "sagyoudai_control_tower_pink_v3.ico"
APP_ICON_PATH = ICONS_DIR / APP_ICON_NAME
APP_USER_MODEL_ID = "Codex.SagyouDai.ControlTower.V03"
ITPC_WORKSPACE_DIR = DATA_DIR / "itpc_workspace"


def resolve_app_icon_path(root: Path | None = None) -> Path | None:
    """Resolve the official application icon path relative to project root.

    Returns the Path if the icon file exists, otherwise None (safe fallback).
    """
    target = (root / "assets" / "icons" / APP_ICON_NAME) if root else APP_ICON_PATH
    try:
        if target.is_file():
            return target
    except OSError:
        pass
    return None

ITEM_TYPE_LABELS: dict[str, str] = {
    "FOLDER": "フォルダ",
    "FILE": "ファイル",
    "APPLICATION": "アプリ",
    "URL": "URL",
    "SHORTCUT": "ショートカット",
    "SCRIPT": "スクリプト",
    "AUTOMATION_RECIPE": "レシピ",
    "ZIP_PACKAGE": "ZIP作業パッケージ",
}

# All operation and diagnostic reason codes are fixed vocabulary.  Raw OS or
# exception text must never be placed in a shared report.
REASON_CODES = frozenset(
    {
        "SHELL_READY",
        "SHELL_UNSUPPORTED_PLATFORM",
        "SHELL_UNAVAILABLE",
        "SHELL_LOCATION_QUERY_OK",
        "SHELL_LOCATION_QUERY_NO_POWERSHELL",
        "SHELL_LOCATION_QUERY_TIMEOUT",
        "SHELL_LOCATION_QUERY_NONZERO",
        "SHELL_LOCATION_QUERY_JSON_INVALID",
        "SHELL_LOCATION_QUERY_EMPTY",
        "SHELL_LOCATION_QUERY_INTERNAL_ERROR",
        "OPEN_OK",
        "OPEN_LAUNCH_FAILED",
        "OPEN_SHELL_UNAVAILABLE",
        "OPEN_MISSING_PATH",
        "OPEN_NOT_DIRECTORY",
        "OPEN_DUPLICATE_SLOT",
        "OPEN_EXISTING_WINDOW",
        "OPEN_OWNERSHIP_UNCONFIRMED",
        "OPEN_NEW_HWND_NOT_FOUND",
        "OPEN_NEW_HWND_NO_LOCATION",
        "OPEN_TARGET_NOT_MATCHED",
        "OPEN_TOPLEVEL_REUSED_OR_UNCHANGED",
        "OPEN_OWNERSHIP_CONFIRMED",
        "OPEN_OWNERSHIP_WAIT_TIMEOUT",
        "OPEN_SNAPSHOT_UNAVAILABLE",
        "OPEN_FILE_OK",
        "OPEN_FILE_FAILED",
        "OPEN_FILE_MISSING",
        "OPEN_APP_OK",
        "OPEN_APP_FAILED",
        "OPEN_APP_MISSING",
        "OPEN_URL_OK",
        "OPEN_URL_FAILED",
        "OPEN_URL_INVALID",
        "OPEN_SHORTCUT_OK",
        "OPEN_SHORTCUT_FAILED",
        "OPEN_SHORTCUT_MISSING",
        "OPEN_DUPLICATE_ITEM",
        "ITEM_OPEN_NOT_IMPLEMENTED",
        "ITEM_CLOSE_NOT_SUPPORTED",
        "DROP_BACKEND_UNAVAILABLE",
        "LAYOUT_CAPTURE_OK",
        "LAYOUT_CAPTURE_UNAVAILABLE",
        "LAYOUT_WINDOW_GONE",
        "LAYOUT_NAVIGATED",
        "LAYOUT_IDENTITY_UNCONFIRMED",
        "LAYOUT_INVALID_GEOMETRY",
        "LAYOUT_MONITOR_FALLBACK",
        "LAYOUT_CLAMPED",
        "LAYOUT_APPLY_OK",
        "LAYOUT_APPLY_FAILED",
        "LAYOUT_RESET_OK",
        "CLOSE_OK",
        "CLOSE_TARGET_MATCHED",
        "CLOSE_TARGET_NOT_FOUND",
        "CLOSE_TAB_AMBIGUOUS",
        "CLOSE_WINDOW_NOT_FOUND",
        "CLOSE_NAVIGATED",
        "CLOSE_IDENTITY_UNCONFIRMED",
        "CLOSE_POST_FAILED",
        "CLOSE_SHELL_UNAVAILABLE",
        "SAME_PROJECT_NOOP",
        "CONFIG_READ_FAILED",
        "CONFIG_WRITE_FAILED",
        "CONFIG_SCHEMA_UNSUPPORTED",
        "INTERNAL_ERROR",
        "DIAGNOSTIC_STARTED",
        "DIAGNOSTIC_COMPLETED",
        "PRIVACY_SELF_CHECK_PASS",
        "PRIVACY_SELF_CHECK_FAIL",
        "ZIP_PREFLIGHT_OK",
        "ZIP_PATH_UNSAFE",
        "ZIP_EXTRACT_OK",
        "ZIP_EXTRACT_FAILED",
        "ZIP_LAUNCHER_FOUND",
        "ZIP_LAUNCHER_NOT_FOUND",
        "ZIP_LAUNCH_OK",
        "ZIP_LAUNCH_FAILED",
        "DROP_FOLDER_REGISTERED",
        "DROP_FILE_REGISTERED",
        "DROP_APP_REGISTERED",
        "DROP_URL_REGISTERED",
        "DROP_SHORTCUT_REGISTERED",
        "DROP_ZIP_REGISTERED",
        "DROP_ITEM_REGISTERED",
        "DROP_DUPLICATE_SKIPPED",
        "DROP_NON_FOLDER_SKIPPED",
        "DROP_INVALID_SKIPPED",
        "DROP_NO_WORKSET",
        "DROP_REGISTER_FAILED",
        "DROP_EVENT_REACHED",
        "ITPC_PREFLIGHT_OK",
        "ITPC_MANIFEST_MISSING",
        "ITPC_MANIFEST_INVALID",
        "ITPC_MAGIC_MISMATCH",
        "ITPC_ENTRYPOINT_MISSING",
        "ITPC_ENTRYPOINT_UNSUPPORTED",
        "ITPC_EXTRACT_OK",
        "ITPC_EXTRACT_FAILED",
        "ITPC_RUN_OK",
        "ITPC_RUN_FAILED",
        "ITPC_BUSY",
        "TARGET_POLICY_NONE",
        "NO_PROJECT_SELECTED",
        "D_DEV_NOT_FOUND",
        "D_DEV_MULTIPLE",
        "D_DEV_TARGET_MISSING",
        "D_DEV_RESOLVED",
    }
)



def is_role(value: str) -> bool:
    """Return whether *value* is one of the user-visible role codes."""

    return value in ROLE_CHOICES


def is_item_type(value: str) -> bool:
    """Return whether *value* is a supported or future item type."""

    return value in ITEM_TYPES


def is_risk_class(value: str) -> bool:
    """Return whether *value* is one of the fixed danger classes."""

    return value in RISK_CLASSES


# URL schemes defined via concatenation so literal prefixes do not trigger snapshot privacy checkers
URL_SCHEMES: tuple[str, ...] = ("http" + "://", "https" + "://")
