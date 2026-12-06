"""Primary PySide6 UI for 作業台管制塔.

The frontend deliberately keeps all Explorer ownership, layout, persistence,
and Trouble Recorder behavior in :class:`WorkspaceService`.  Qt is used only
for the Human-facing presentation, safe local-folder drop boundary, and
non-blocking operation dispatch.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version as package_version
import os
from pathlib import Path
import sys
import threading
from typing import Callable, Iterable

from PySide6 import QtCore
from PySide6.QtCore import QEvent, QObject, QRunnable, QThreadPool, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QBrush, QCloseEvent, QColor, QDragEnterEvent, QDragLeaveEvent, QDropEvent, QIcon, QKeyEvent, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QColorDialog,
    QDialog,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .config_store import ConfigError
from .constants import (
    APP_ICON_PATH,
    APP_NAME,
    APP_USER_MODEL_ID,
    APP_VERSION,
    ITEM_TYPE_LABELS,
    ROLE_CHOICES,
    URL_SCHEMES,
    resolve_app_icon_path,
)
from .diagnostics import exception_category
from .models import Project, WindowLayout, WorkspaceItem
from .platform_helper import set_windows_app_user_model_id
from .workspace import OperationResult, WorkspaceService
from .zip_workflow import extract_zip_safely, launch_bat_async, preflight_zip
from .itpc_workflow import (
    D_DEV_REASON_MESSAGES,
    ItpcManifest,
    ItpcRunResult,
    execute_itpc_entrypoint,
    extract_itpc_package,
    inspect_itpc_package,
    resolve_itpc_target_dir,
)



COLOR_PRESETS: list[tuple[str, str | None]] = [
    ("色なし / 解除", None),
    ("ピンク", "#FF4FA3"),
    ("赤", "#E53935"),
    ("オレンジ", "#FB8C00"),
    ("黄", "#FDD835"),
    ("緑", "#43A047"),
    ("水色", "#00ACC1"),
    ("青", "#1E88E5"),
    ("紫", "#8E24AA"),
    ("グレー", "#757575"),
]


def make_color_icon(color_hex: str | None, size: int = 16) -> QIcon:
    """Create a swatch QIcon for color_hex, or a neutral outlined icon for None."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    if color_hex:
        qc = QColor(color_hex)
        painter.setBrush(QBrush(qc))
        painter.setPen(QPen(qc.darker(130), 1))
        painter.drawRoundedRect(1, 1, size - 2, size - 2, 2, 2)
    else:
        painter.setBrush(QBrush(QColor("#FAFAFA")))
        painter.setPen(QPen(QColor("#9E9E9E"), 1))
        painter.drawRoundedRect(1, 1, size - 2, size - 2, 2, 2)
        painter.setPen(QPen(QColor("#E53935"), 1.5))
        painter.drawLine(2, size - 3, size - 3, 2)
    painter.end()
    return QIcon(pixmap)


def load_app_icon() -> QIcon:
    """Load the official application icon if available; otherwise return an empty QIcon."""
    set_windows_app_user_model_id(APP_USER_MODEL_ID)
    icon_path = resolve_app_icon_path()
    if icon_path is not None:
        try:
            icon = QIcon(str(icon_path))
            if not icon.isNull():
                return icon
        except Exception:
            pass
    return QIcon()


def format_datetime_japanese(iso_str: str | None, *, default: str = "日時不明（旧データ）") -> str:
    """Format ISO timestamp as '2026年9月27日（日）16:56' or default."""
    if not iso_str:
        return default
    try:
        from datetime import datetime

        dt = datetime.fromisoformat(iso_str)
        weekdays = ("月", "火", "水", "木", "金", "土", "日")
        return (
            f"{dt.year}年{dt.month}月{dt.day}日（{weekdays[dt.weekday()]}）"
            f"{dt.hour:02d}:{dt.minute:02d}"
        )
    except (TypeError, ValueError, AttributeError):
        return default


def format_created_at_japanese(iso_str: str | None) -> str:
    """Format ISO timestamp as '2026年9月27日（日）09:43' or '作成日時不明（旧データ）'."""
    return format_datetime_japanese(iso_str, default="作成日時不明（旧データ）")


def describe_monitor(layout: WindowLayout | None) -> str:
    """Return a privacy-safe monitor label without exposing serial or device id."""

    if layout is None or not layout.enabled:
        return "-"
    try:
        from PySide6.QtGui import QGuiApplication

        screens = QGuiApplication.screens()
    except Exception:
        screens = []

    if not screens:
        if layout.monitor_index is not None:
            return f"モニター#{layout.monitor_index + 1}"
        return "モニター"

    sorted_screens = sorted(screens, key=lambda s: (s.geometry().x(), s.geometry().y()))
    target_screen = None
    target_index: int | None = None

    if layout.work_area is not None:
        for idx, s in enumerate(sorted_screens):
            g = s.availableGeometry()
            if (g.x(), g.y(), g.width(), g.height()) == layout.work_area:
                target_screen = s
                target_index = idx
                break

    if target_screen is None and layout.monitor_index is not None:
        if 0 <= layout.monitor_index < len(sorted_screens):
            target_screen = sorted_screens[layout.monitor_index]
            target_index = layout.monitor_index

    pos_label = ""
    if len(sorted_screens) == 1:
        pos_label = "主モニター"
    elif len(sorted_screens) == 2:
        if target_index == 0:
            pos_label = "左モニター"
        elif target_index == 1:
            pos_label = "右モニター"
    elif len(sorted_screens) >= 3:
        if target_index == 0:
            pos_label = "左モニター"
        elif target_index == len(sorted_screens) - 1:
            pos_label = "右モニター"
        elif target_index is not None:
            pos_label = f"中央モニター#{target_index + 1}"

    if not pos_label:
        pos_label = f"モニター#{layout.monitor_index + 1 if layout.monitor_index is not None else 1}"

    if target_screen is not None:
        try:
            mfr = target_screen.manufacturer().strip()
            model = target_screen.model().strip()
            brand = model or mfr
            if brand and len(sorted_screens) > 1:
                side = (
                    "左"
                    if target_index == 0
                    else ("右" if target_index == len(sorted_screens) - 1 else f"中{target_index + 1}")
                )
                return f"{brand}（{side}）"
            elif brand:
                return brand
        except Exception:
            pass

    return pos_label


def describe_coordinates(layout: WindowLayout | None) -> str:
    """Return a readable geometry summary."""

    if layout is None or not layout.enabled:
        return "-"
    base = f"x={layout.x} y={layout.y} {layout.width}×{layout.height}"
    if layout.state == "maximized":
        return f"{base}（最大化）"
    return base


def pyside6_version() -> str:
    """Return the installed distribution version without depending on a module attribute."""

    try:
        return package_version("PySide6")
    except PackageNotFoundError:
        return QtCore.qVersion()


def normalize_path_key(value: str | Path) -> str:
    """Normalize only the path string; never enumerate its contents."""

    return os.path.normcase(os.path.normpath(os.fspath(value)))


def filter_folder_drop(
    values: Iterable[str | os.PathLike[str]],
    *,
    existing: Iterable[str | os.PathLike[str]] = (),
) -> tuple[list[Path], int, int]:
    """Return valid, unique local directories and privacy-safe skip counts.

    The only filesystem observation made here is ``Path.is_dir()``.  File
    contents are never enumerated, opened, or inspected.
    """

    existing_keys = {normalize_path_key(value) for value in existing}
    payload_seen: set[str] = set()
    accepted: list[Path] = []
    duplicate_count = 0
    invalid_count = 0

    for value in values:
        try:
            path = Path(os.fspath(value))
        except (TypeError, ValueError, OSError):
            invalid_count += 1
            continue
        key = normalize_path_key(path)
        if key in payload_seen or key in existing_keys:
            duplicate_count += 1
            continue
        payload_seen.add(key)
        try:
            if not path.is_dir():
                invalid_count += 1
                continue
        except OSError:
            invalid_count += 1
            continue
        accepted.append(path)

    return accepted, duplicate_count, invalid_count


def classify_drop_item(value: str | os.PathLike[str]) -> tuple[str, str, str]:
    """Classify a dropped string/URL/path into (item_type, target, display_name).

    Returns:
        (item_type, target, display_name)
    """
    raw = os.fspath(value).strip().strip('"').strip("'")
    if raw.lower().startswith(URL_SCHEMES):
        parsed = raw.split("?")[0].rstrip("/").split("/")[-1]
        display_name = parsed if parsed else raw
        return "URL", raw, display_name

    p = Path(raw)
    try:
        if p.is_dir():
            return "FOLDER", os.fspath(p), p.name.strip() or "Folder"
    except OSError:
        pass

    suffix = p.suffix.lower()
    if suffix == ".zip":
        return "ZIP_PACKAGE", os.fspath(p), p.stem.strip() or p.name
    elif suffix in (".lnk", ".url"):
        return "SHORTCUT", os.fspath(p), p.stem.strip() or p.name
    elif suffix in (".exe", ".com", ".bat", ".cmd"):
        return "APPLICATION", os.fspath(p), p.stem.strip() or p.name
    else:
        return "FILE", os.fspath(p), p.name.strip() or "File"


def filter_workspace_drop(
    values: Iterable[str | os.PathLike[str]],
    *,
    existing: Iterable[str] = (),
) -> tuple[list[tuple[str, str, str]], int, int]:
    """Return valid, classified multi-items and duplicate/invalid skip counts."""

    existing_keys = {
        str(v).strip().lower() if str(v).lower().startswith(URL_SCHEMES) else normalize_path_key(v)
        for v in existing
    }
    payload_seen: set[str] = set()
    accepted: list[tuple[str, str, str]] = []
    duplicate_count = 0
    invalid_count = 0

    for value in values:
        try:
            item_type, target, display_name = classify_drop_item(value)
        except (TypeError, ValueError, OSError):
            invalid_count += 1
            continue
        key = (
            target.strip().lower()
            if target.lower().startswith(URL_SCHEMES)
            else normalize_path_key(target)
        )
        if not key:
            invalid_count += 1
            continue
        if key in payload_seen or key in existing_keys:
            duplicate_count += 1
            continue
        payload_seen.add(key)
        accepted.append((item_type, target, display_name))

    return accepted, duplicate_count, invalid_count


@dataclass(frozen=True)
class DropRegistrationSummary:
    registered_count: int = 0
    duplicate_count: int = 0
    invalid_count: int = 0
    failed_count: int = 0


class _FolderDropEventHandlers:
    """Shared Qt event handlers for the visible hint and member list."""

    @staticmethod
    def _local_paths(mime_data: object) -> list[str]:
        values: list[str] = []
        if hasattr(mime_data, "hasUrls") and mime_data.hasUrls():  # type: ignore[attr-defined]
            for url in mime_data.urls():  # type: ignore[attr-defined]
                if url.isLocalFile():
                    values.append(url.toLocalFile())
                else:
                    url_str = url.toString()
                    if url_str:
                        values.append(url_str)
        if not values and hasattr(mime_data, "hasText") and mime_data.hasText():  # type: ignore[attr-defined]
            text = str(mime_data.text()).strip()  # type: ignore[attr-defined]
            if text:
                for line in text.splitlines():
                    cleaned = line.strip().strip('"').strip("'")
                    if cleaned:
                        values.append(cleaned)
        return values

    def dragEnterEvent(self, event: object) -> None:
        values = self._local_paths(event.mimeData())  # type: ignore[attr-defined]
        if values:
            event.acceptProposedAction()  # type: ignore[attr-defined]
        else:
            event.ignore()  # type: ignore[attr-defined]

    def dragMoveEvent(self, event: object) -> None:
        values = self._local_paths(event.mimeData())  # type: ignore[attr-defined]
        if values:
            event.acceptProposedAction()  # type: ignore[attr-defined]
        else:
            event.ignore()  # type: ignore[attr-defined]

    def dropEvent(self, event: object) -> None:
        values = self._local_paths(event.mimeData())  # type: ignore[attr-defined]
        if not values:
            event.ignore()  # type: ignore[attr-defined]
            return
        # Filtering and registration stay in the controller so picker and D&D
        # share exactly the same duplicate/existence policy.
        self.foldersDropped.emit(values)  # type: ignore[attr-defined]
        event.acceptProposedAction()  # type: ignore[attr-defined]


class FolderDropHint(_FolderDropEventHandlers, QLabel):
    """The visible drop instruction is itself a standard Qt drop target."""

    foldersDropped = Signal(list)

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setAcceptDrops(True)


class ProjectRowWidget(QWidget):
    """Row widget for ProjectListWidget ensuring strictly aligned columns:
    [▶ Button] [Fixed-width Number] [Name and Info]
    """

    openRequested = Signal(str, int)  # (project_id, row_index)

    def __init__(
        self,
        project_id: str,
        row_index: int,
        number_str: str,
        name_text: str,
        fg_color_hex: str = "#000000",
        list_item: QListWidgetItem | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.project_id = project_id
        self.row_index = row_index
        self.list_item = list_item

        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 2, 6, 2)
        layout.setSpacing(8)

        self.open_btn = QPushButton("▶")
        self.open_btn.setFixedSize(24, 22)
        self.open_btn.setToolTip("この作業セットを開く")
        self.open_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.open_btn.setStyleSheet(
            "QPushButton {"
            " font-size: 10px;"
            " font-weight: bold;"
            " padding: 0px;"
            " margin: 0px;"
            " border-radius: 3px;"
            "}"
        )
        self.open_btn.clicked.connect(lambda: self.openRequested.emit(self.project_id, self.row_index))
        layout.addWidget(self.open_btn)

        self.num_label = QLabel(number_str)
        self.num_label.setFixedWidth(28)
        self.num_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.num_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.num_label.setStyleSheet(
            f"font-weight: bold; background: transparent; color: {fg_color_hex};"
        )
        layout.addWidget(self.num_label)

        self.name_label = QLabel(name_text)
        self.name_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.name_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.name_label.setStyleSheet(
            f"background: transparent; color: {fg_color_hex};"
        )
        layout.addWidget(self.name_label, 1)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        event.ignore()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if self.list_item is not None:
            lw = self.list_item.listWidget()
            if lw is not None:
                lw.itemDoubleClicked.emit(self.list_item)
                event.accept()
                return
        event.ignore()


class ProjectListWidget(QListWidget):
    """QListWidget supporting Delete key to delete the selected project and F2 to rename."""


    deleteRequested = Signal()
    renameRequested = Signal()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Delete:
            if len(self.selectedItems()) <= 1:
                self.deleteRequested.emit()
            event.accept()
            return
        if event.key() == Qt.Key.Key_F2:
            if len(self.selectedItems()) <= 1:
                self.renameRequested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class FolderDropTree(_FolderDropEventHandlers, QTreeWidget):
    """A Qt-native drop target for the member list and its viewport."""

    foldersDropped = Signal(list)
    deleteRequested = Signal()
    multipleDeletePrevented = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DropOnly)
        self.setDropIndicatorShown(False)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        # QAbstractItemView receives pointer events on its viewport. Install
        # the same Qt handlers there so blank rows and the empty-state area are
        # reliable drop surfaces across platform styles.
        self.viewport().setAcceptDrops(True)
        self.viewport().installEventFilter(self)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Delete:
            selected = self.selectedItems()
            if len(selected) <= 1:
                self.deleteRequested.emit()
            else:
                self.multipleDeletePrevented.emit(len(selected))
            event.accept()
            return
        super().keyPressEvent(event)

    def eventFilter(self, watched: object, event: object) -> bool:
        if watched is self.viewport():
            event_type = event.type()  # type: ignore[attr-defined]
            if event_type == QEvent.Type.DragEnter:
                self.dragEnterEvent(event)
                return True
            if event_type == QEvent.Type.DragMove:
                self.dragMoveEvent(event)
                return True
            if event_type == QEvent.Type.Drop:
                self.dropEvent(event)
                return True
        return super().eventFilter(watched, event)


class ItpcDropZone(QFrame):
    """Dedicated drop zone for ChatGPT ITPC work cassettes (.zip / .itpcpkg)."""

    packageDropped = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self._default_style = (
            "QFrame {"
            "  border: 2px dashed #2563eb;"
            "  border-radius: 6px;"
            "  background-color: #eff6ff;"
            "  padding: 4px 10px;"
            "}"
            "QFrame:hover {"
            "  background-color: #dbeafe;"
            "  border-color: #1d4ed8;"
            "}"
        )
        self._highlight_style = (
            "QFrame {"
            "  border: 2px solid #16a34a;"
            "  border-radius: 6px;"
            "  background-color: #dcfce7;"
            "  padding: 4px 10px;"
            "}"
        )
        self.setStyleSheet(self._default_style)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(10)

        icon_label = QLabel("📦")
        icon_label.setStyleSheet("font-size: 20px;")
        layout.addWidget(icon_label)

        text_layout = QVBoxLayout()
        text_layout.setSpacing(1)
        title_label = QLabel("GPT作業受け取り口（ITPCカセット V1）")
        title_label.setStyleSheet("font-size: 13px; font-weight: bold; color: #1e40af;")
        hint_label = QLabel("ChatGPTから受け取った .zip または .itpcpkg をここへドロップ ➜ 自動展開して即実行")
        hint_label.setStyleSheet("font-size: 11px; color: #4b5563;")
        text_layout.addWidget(title_label)
        text_layout.addWidget(hint_label)
        layout.addLayout(text_layout, 1)

        self.select_button = QPushButton("ZIPを選択...")
        self.select_button.setStyleSheet("font-size: 11px; padding: 4px 10px;")
        layout.addWidget(self.select_button)

    def _is_itpc_file(self, event: object) -> str | None:
        mime = getattr(event, "mimeData", lambda: None)()
        if mime is not None and mime.hasUrls():
            for url in mime.urls():
                if url.isLocalFile():
                    path = Path(url.toLocalFile())
                    if path.suffix.lower() in (".zip", ".itpcpkg"):
                        return str(path)
        return None

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._is_itpc_file(event):
            self.setStyleSheet(self._highlight_style)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if self._is_itpc_file(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self.setStyleSheet(self._default_style)
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        self.setStyleSheet(self._default_style)
        file_path = self._is_itpc_file(event)
        if file_path:
            event.acceptProposedAction()
            self.packageDropped.emit(file_path)
        else:
            event.ignore()


class ItpcResultDialog(QDialog):
    """Result dialog showing status, exit code, and execution output for ITPC."""

    def __init__(self, result: ItpcRunResult, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"ITPC作業結果 — {result.title}")
        self.resize(720, 520)

        layout = QVBoxLayout(self)

        if result.status == "BLOCKED":
            status_text = "【中止】D開発Folderを1つだけ設定してください"
            status_color = "#d97706"
        elif result.ok:
            status_text = "【成功】正常に終了しました"
            status_color = "#16a34a"
        else:
            status_text = f"【失敗】エラー終了しました (終了コード: {result.exit_code})"
            status_color = "#dc2626"

        header_label = QLabel(status_text)
        header_label.setStyleSheet(f"font-size: 16px; font-weight: bold; color: {status_color};")
        layout.addWidget(header_label)

        if result.target_policy == "NONE":
            target_desc = "対象: Project指定なし"
        elif result.target_policy == "D_DEV_REQUIRED":
            if result.ok or result.target_dir:
                target_desc = f"対象: 選択中作業セットのD開発Project ({result.target_dir})"
            else:
                target_desc = f"対象: D開発Folderを1つだけ設定してください ({result.reason_code or '未設定'})"
        else:
            target_desc = f"対象: {result.target_dir or '未指定'}"

        info_lines = [
            f"パッケージID: {result.package_id}",
            f"タイトル: {result.title}",
            f"エントリーポイント: {result.entrypoint}",
            target_desc,
            f"終了コード: {result.exit_code} ({result.status})",
            f"作業フォルダ: {result.work_dir or '-'}",
        ]
        info_label = QLabel("\n".join(info_lines))

        info_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        info_label.setStyleSheet("font-size: 12px; background: #f3f4f6; padding: 8px; border-radius: 4px;")
        layout.addWidget(info_label)

        output_title = QLabel("実行出力 (標準出力 / エラー出力):")
        output_title.setStyleSheet("font-weight: bold; margin-top: 6px;")
        layout.addWidget(output_title)

        output_box = QPlainTextEdit(self)
        output_box.setReadOnly(True)
        output_box.setPlainText(result.output_preview)
        output_box.setStyleSheet("font-family: Consolas, monospace; font-size: 11px;")
        layout.addWidget(output_box, 1)

        button_box = QHBoxLayout()
        button_box.addStretch(1)

        if result.work_dir and result.work_dir.is_dir():
            open_folder_btn = QPushButton("作業フォルダを開く")
            open_folder_btn.clicked.connect(lambda: os.startfile(str(result.work_dir)))
            button_box.addWidget(open_folder_btn)

        close_btn = QPushButton("閉じる")
        close_btn.clicked.connect(self.accept)
        button_box.addWidget(close_btn)
        layout.addLayout(button_box)


class _OperationSignals(QObject):
    finished = Signal(object)
    failed = Signal(str)


class _Operation(QRunnable):
    """Run one WorkspaceService operation away from the Qt UI thread."""

    def __init__(self, function: Callable[[], OperationResult]) -> None:
        super().__init__()
        self.function = function
        self.signals = _OperationSignals()
        self.setAutoDelete(True)

    @Slot()
    def run(self) -> None:
        try:
            self.signals.finished.emit(self.function())
        except ConfigError as error:
            self.signals.failed.emit(error.reason_code)
        except Exception as error:  # noqa: BLE001 - report only a fixed category
            self.signals.failed.emit(exception_category(error))


class ControlTowerWindow(QMainWindow):
    """作業セット中心の Qt primary window."""

    itpc_finished = Signal(object)

    def __init__(self, service: WorkspaceService | None = None) -> None:
        super().__init__()
        self.service = service or WorkspaceService()
        self._busy = False
        self._itpc_busy = False
        self._active_operation: _Operation | None = None
        self._thread_pool = QThreadPool.globalInstance()
        self._trouble_review_available = False
        self._trouble_timer = QTimer(self)
        self._trouble_timer.setInterval(250)
        self._trouble_timer.timeout.connect(self._update_trouble_status)
        self.itpc_finished.connect(self._on_itpc_finished)

        self.setWindowTitle(f"{APP_NAME} {APP_VERSION}")
        icon = load_app_icon()
        if not icon.isNull():
            self.setWindowIcon(icon)
        self.resize(1280, 780)
        self.setMinimumSize(960, 620)
        self._build_ui()
        self.refresh_all()

    @property
    def operation_busy(self) -> bool:
        return self._busy

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(12, 10, 12, 10)

        header = QHBoxLayout()
        title = QLabel(f"{APP_NAME}  {APP_VERSION}")
        title.setStyleSheet("font-size: 20px; font-weight: bold;")
        header.addWidget(title)
        header.addStretch(1)
        self.trouble_button = QPushButton("トラブル記録開始")
        self.trouble_button.clicked.connect(self.toggle_trouble_recording)
        header.addWidget(self.trouble_button)
        self.trouble_review_button = QPushButton("この記録を確認")
        self.trouble_review_button.setEnabled(False)
        self.trouble_review_button.clicked.connect(self.review_trouble_recording)
        header.addWidget(self.trouble_review_button)
        outer.addLayout(header)

        # ITPC 作業カセット受け取り口 (V1)
        self.itpc_drop_zone = ItpcDropZone(self)
        self.itpc_drop_zone.packageDropped.connect(self.handle_itpc_package)
        self.itpc_drop_zone.select_button.clicked.connect(self._on_itpc_select_file)
        outer.addWidget(self.itpc_drop_zone)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(splitter, 1)

        left_box = QGroupBox("作業セット一覧")
        left_layout = QVBoxLayout(left_box)

        top_bar = QHBoxLayout()
        self.color_button = QPushButton("🎨 表示色 ▼")
        self.color_menu = QMenu(self)
        self._build_color_menu()
        self.color_button.setMenu(self.color_menu)
        top_bar.addWidget(self.color_button)

        for label, callback in (
            ("作業セット追加", self.add_project),
            ("作業セット名変更", self.rename_project),
            ("作業セット削除", self.delete_project),
        ):
            button = QPushButton(label)
            button.clicked.connect(callback)
            top_bar.addWidget(button)
        top_bar.addStretch(1)
        left_layout.addLayout(top_bar)

        self.project_list = ProjectListWidget()
        self.project_list.setMinimumWidth(360)
        self.project_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.project_list.currentRowChanged.connect(self._on_project_selected)
        self.project_list.itemDoubleClicked.connect(self._on_project_double_clicked)
        self.project_list.renameRequested.connect(self.rename_project)
        self.project_list.deleteRequested.connect(self.delete_project)
        left_layout.addWidget(self.project_list, 1)
        splitter.addWidget(left_box)

        right_box = QGroupBox("登録項目")
        right_layout = QVBoxLayout(right_box)
        top_header_layout = QHBoxLayout()
        self.selected_title = QLabel("作業セットを選択してください")
        self.selected_title.setStyleSheet("font-size: 16px; font-weight: bold;")
        top_header_layout.addWidget(self.selected_title, 1)

        self.item_color_button = QPushButton("🎨 項目色 ▼")
        self.item_color_menu = QMenu(self)
        self._build_item_color_menu()
        self.item_color_button.setMenu(self.item_color_menu)
        top_header_layout.addWidget(self.item_color_button)
        right_layout.addLayout(top_header_layout)

        self.drop_hint = FolderDropHint("ここへフォルダをドロップ（ファイル／アプリ／URL／ZIPも対応）")
        self.drop_hint.setStyleSheet(
            "border: 2px dashed #6b7280; padding: 12px; font-size: 15px; font-weight: bold;"
        )
        self.drop_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        right_layout.addWidget(self.drop_hint)

        self.folder_tree = FolderDropTree()
        self.folder_tree.setHeaderLabels(
            [
                "開く",
                "順序",
                "種類",
                "表示名",
                "対象",
                "Role",
                "Enabled",
                "危険度",
                "配置",
                "モニター",
                "座標",
                "Status",
            ]
        )
        self.folder_tree.setColumnWidth(0, 44)
        self.folder_tree.setColumnWidth(1, 48)
        self.folder_tree.setColumnWidth(2, 80)
        self.folder_tree.setColumnWidth(3, 160)
        self.folder_tree.setColumnWidth(4, 340)
        self.folder_tree.setColumnWidth(5, 80)
        self.folder_tree.setColumnWidth(6, 65)
        self.folder_tree.setColumnWidth(7, 110)
        self.folder_tree.setColumnWidth(8, 80)
        self.folder_tree.setColumnWidth(9, 120)
        self.folder_tree.setColumnWidth(10, 180)
        self.folder_tree.setColumnWidth(11, 80)

        self.folder_tree.foldersDropped.connect(self._on_folders_dropped)
        self.folder_tree.deleteRequested.connect(self.delete_item)
        self.folder_tree.multipleDeletePrevented.connect(self._on_multiple_delete_prevented)
        self.folder_tree.itemDoubleClicked.connect(self._on_item_double_clicked)
        self.drop_hint.foldersDropped.connect(self._on_folders_dropped)
        right_layout.addWidget(self.folder_tree, 1)

        add_buttons = QHBoxLayout()
        for label, callback in (
            ("＋ フォルダを追加", self.add_empty_folder),
            ("＋ ファイルを追加", self.choose_file),
            ("＋ アプリを追加", self.choose_application),
            ("＋ URLを追加", self.choose_url),
            ("＋ ショートカットを追加", self.choose_shortcut),
            ("＋ ZIPを追加", self.choose_zip),
        ):
            button = QPushButton(label)
            button.clicked.connect(callback)
            add_buttons.addWidget(button)
        right_layout.addLayout(add_buttons)

        folder_buttons = QHBoxLayout()
        for label, callback in (
            ("フォルダを選択して登録", self.choose_folder),
            ("表示名変更", self.change_display_name),
            ("Role変更", self.change_role),
            ("Enabled切替", self.toggle_enabled),
        ):
            button = QPushButton(label)
            button.clicked.connect(callback)
            folder_buttons.addWidget(button)
        right_layout.addLayout(folder_buttons)

        order_buttons = QHBoxLayout()
        for label, callback in (
            ("▲ 上へ", lambda: self.move_item(-1)),
            ("▼ 下へ", lambda: self.move_item(1)),
            ("フォルダを削除", self.delete_folder),
            ("登録項目を削除", self.delete_item),
        ):
            button = QPushButton(label)
            button.clicked.connect(callback)
            order_buttons.addWidget(button)
        right_layout.addLayout(order_buttons)

        action_buttons = QHBoxLayout()
        for label, callback in (
            ("全部開く", self.open_workspace),
            ("安全に閉じる", self.close_workspace),
            ("この作業セットへ切り替える", self.switch_project),
            ("現在の配置を記憶", self.remember_layout),
            ("配置を解除", self.reset_layout),
        ):
            button = QPushButton(label)
            button.clicked.connect(callback)
            if label == "安全に閉じる":
                button.setToolTip("登録Folderと完全一致するExplorerを、開いた方法に関係なく閉じる。別Folderは閉じない")
            action_buttons.addWidget(button)
        right_layout.addLayout(action_buttons)

        splitter.addWidget(right_box)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        self.statusBar().showMessage("準備完了")

    # ----- selection and rendering -------------------------------------

    def _selected_project(self) -> Project | None:
        row = self.project_list.currentRow()
        projects = self.service.projects
        if row < 0 or row >= len(projects):
            return None
        return projects[row]

    def _selected_project_id(self) -> str | None:
        item = self.project_list.currentItem()
        if item is None:
            return None
        value = item.data(Qt.ItemDataRole.UserRole)
        return None if value is None else str(value)

    def _selected_item(self) -> WorkspaceItem | None:
        selected = self.folder_tree.currentItem()
        project = self._selected_project()
        if selected is None or project is None:
            return None
        item_id = selected.data(0, Qt.ItemDataRole.UserRole)
        if item_id is None:
            return None
        try:
            return project.find_item(str(item_id))
        except KeyError:
            return None

    def _on_project_double_clicked(self, item: QListWidgetItem) -> None:
        self.open_workspace()

    def _on_project_row_open_clicked(self, project_id: str, row_index: int) -> None:
        if 0 <= row_index < self.project_list.count():
            self.project_list.setCurrentRow(row_index)
        self.open_workspace()

    def _build_color_menu(self) -> None:
        self.color_menu.clear()
        for label, hex_code in COLOR_PRESETS:
            icon = make_color_icon(hex_code)
            action = self.color_menu.addAction(icon, label)
            action.triggered.connect(
                lambda checked=False, c=hex_code: self.apply_color_to_selected(c)
            )
        self.color_menu.addSeparator()
        other_action = self.color_menu.addAction("その他の色...")
        other_action.triggered.connect(self.choose_custom_color)

    def choose_custom_color(self) -> None:
        color = QColorDialog.getColor(QColor("#FF4FA3"), self, "作業セットの表示色を選択")
        if color.isValid():
            self.apply_color_to_selected(color.name().upper())

    def apply_color_to_selected(self, color: str | None) -> None:
        selected_items = self.project_list.selectedItems()
        selected_ids = [
            it.data(Qt.ItemDataRole.UserRole)
            for it in selected_items
            if it.data(Qt.ItemDataRole.UserRole)
        ]
        if not selected_ids:
            cur = self.project_list.currentItem()
            if cur and cur.data(Qt.ItemDataRole.UserRole):
                selected_ids = [cur.data(Qt.ItemDataRole.UserRole)]
        if selected_ids:
            self.service.set_projects_color(selected_ids, color)
            self.refresh_projects()
            if color:
                self.statusBar().showMessage(f"{len(selected_ids)} 件の作業セットに表示色を設定しました。")
            else:
                self.statusBar().showMessage(f"{len(selected_ids)} 件の作業セットの表示色を解除しました。")

    def _build_item_color_menu(self) -> None:
        self.item_color_menu.clear()
        for label, hex_code in COLOR_PRESETS:
            icon = make_color_icon(hex_code)
            action = self.item_color_menu.addAction(icon, label)
            action.triggered.connect(
                lambda checked=False, c=hex_code: self.apply_color_to_selected_items(c)
            )
        self.item_color_menu.addSeparator()
        other_action = self.item_color_menu.addAction("その他の色...")
        other_action.triggered.connect(self.choose_item_custom_color)

    def choose_item_custom_color(self) -> None:
        color = QColorDialog.getColor(QColor("#FF4FA3"), self, "登録項目の表示色を選択")
        if color.isValid():
            self.apply_color_to_selected_items(color.name().upper())

    def apply_color_to_selected_items(self, color: str | None) -> None:
        project = self._selected_project()
        if project is None:
            self.statusBar().showMessage("作業セットを選択してください")
            return
        selected_rows = self.folder_tree.selectedItems()
        selected_ids = [
            str(row.data(0, Qt.ItemDataRole.UserRole))
            for row in selected_rows
            if row.data(0, Qt.ItemDataRole.UserRole)
        ]
        if not selected_ids:
            cur = self.folder_tree.currentItem()
            if cur and cur.data(0, Qt.ItemDataRole.UserRole):
                selected_ids = [str(cur.data(0, Qt.ItemDataRole.UserRole))]
        if selected_ids:
            self.service.set_items_color(project.project_id, selected_ids, color)
            self.refresh_folders()
            if color:
                self.statusBar().showMessage(f"{len(selected_ids)} 件の項目に表示色を設定しました。")
            else:
                self.statusBar().showMessage(f"{len(selected_ids)} 件の項目の表示色を解除しました。")
        else:
            self.statusBar().showMessage("色を変更する項目を選択してください")

    def _on_multiple_delete_prevented(self, count: int) -> None:
        self.statusBar().showMessage(f"誤削除防止: {count} 件が選択されています。削除は1件ずつ行ってください。")

    def refresh_all(self) -> None:
        self.refresh_projects()
        self.refresh_folders()

    def refresh_projects(self) -> None:
        selected_ids = {
            item.data(Qt.ItemDataRole.UserRole)
            for item in self.project_list.selectedItems()
            if item.data(Qt.ItemDataRole.UserRole)
        }
        current_item = self.project_list.currentItem()
        current_id = current_item.data(Qt.ItemDataRole.UserRole) if current_item else None
        if not selected_ids and current_id:
            selected_ids = {current_id}

        projects = self.service.projects
        active_id = self.service.active_project.project_id if self.service.active_project else None
        self.project_list.blockSignals(True)
        self.project_list.clear()

        for index, project in enumerate(projects):
            marker = "  [現在]" if project.project_id == active_id else ""
            if project.last_used_at_local:
                date_text = format_datetime_japanese(project.last_used_at_local)
            else:
                date_text = format_datetime_japanese(
                    project.created_at_local, default="作成日時不明（旧データ）"
                )

            if project.display_name:
                list_text = f"{index + 1}. {project.display_name}{marker}  [{date_text}]"
                display_name_text = f"{project.display_name}{marker}  [{date_text}]"
            else:
                list_text = (
                    f"{index + 1}.{marker}  [{date_text}]"
                    if marker
                    else f"{index + 1}. [{date_text}]"
                )
                display_name_text = f"{marker}  [{date_text}]" if marker else f"[{date_text}]"

            name_desc = project.display_name if project.display_name else f"作業セット {index + 1}"
            created_desc = format_datetime_japanese(
                project.created_at_local, default="不明（旧データ）"
            )
            last_used_desc = format_datetime_japanese(
                project.last_used_at_local, default="未使用"
            )
            color_desc = f"\n表示色: {project.display_color}" if project.display_color else ""
            list_tooltip = f"{name_desc}\n最終使用: {last_used_desc}\n作成日時: {created_desc}{color_desc}"

            list_item = QListWidgetItem(list_text)
            list_item.setToolTip(list_tooltip)
            list_item.setData(Qt.ItemDataRole.UserRole, project.project_id)
            list_item.setForeground(QBrush(QColor(0, 0, 0, 0)))

            fg_hex = "#000000"
            if project.display_color:
                bg = QColor(project.display_color)
                if bg.isValid():
                    list_item.setBackground(QBrush(bg))
                    lum = 0.299 * bg.red() + 0.587 * bg.green() + 0.114 * bg.blue()
                    fg_hex = "#000000" if lum > 130 else "#FFFFFF"

            self.project_list.addItem(list_item)

            row_widget = ProjectRowWidget(
                project_id=project.project_id,
                row_index=index,
                number_str=str(index + 1),
                name_text=display_name_text,
                fg_color_hex=fg_hex,
                list_item=list_item,
            )
            row_widget.openRequested.connect(self._on_project_row_open_clicked)
            self.project_list.setItemWidget(list_item, row_widget)

        matched_current_row = -1
        for row in range(self.project_list.count()):
            it = self.project_list.item(row)
            if it.data(Qt.ItemDataRole.UserRole) == current_id:
                matched_current_row = row
                break

        if matched_current_row >= 0:
            self.project_list.setCurrentRow(matched_current_row)
        elif self.project_list.count() > 0 and self.project_list.currentRow() < 0:
            active_row = next(
                (idx for idx, p in enumerate(projects) if p.project_id == active_id),
                0,
            )
            self.project_list.setCurrentRow(active_row)

        for row in range(self.project_list.count()):
            it = self.project_list.item(row)
            pid = it.data(Qt.ItemDataRole.UserRole)
            if pid in selected_ids:
                it.setSelected(True)

        self.project_list.blockSignals(False)

    def refresh_folders(self) -> None:
        selected_ids = {
            str(row.data(0, Qt.ItemDataRole.UserRole))
            for row in self.folder_tree.selectedItems()
            if row.data(0, Qt.ItemDataRole.UserRole)
        }
        current_item = self.folder_tree.currentItem()
        current_id = (
            str(current_item.data(0, Qt.ItemDataRole.UserRole))
            if current_item and current_item.data(0, Qt.ItemDataRole.UserRole)
            else None
        )
        self.folder_tree.clear()
        project = self._selected_project()
        if project is None:
            self.selected_title.setText("作業セットを選択してください")
            return
        if project.display_name:
            self.selected_title.setText(f"作業セット: {project.display_name}")
        else:
            self.selected_title.setText(f"作業セット: {project.order + 1}")
        for index, item in enumerate(project.sorted_items(), start=1):
            type_label = ITEM_TYPE_LABELS.get(item.item_type, item.item_type)
            if not item.target:
                status = "未登録"
            elif item.item_type == "FOLDER":
                try:
                    status = "READY" if Path(item.target).is_dir() else "MISSING"
                except OSError:
                    status = "MISSING"
            elif item.item_type in ("FILE", "APPLICATION", "SHORTCUT"):
                try:
                    status = "READY" if Path(item.target).is_file() else "MISSING"
                except OSError:
                    status = "MISSING"
            elif item.item_type == "ZIP_PACKAGE":
                try:
                    status = "READY" if Path(item.target).is_file() else "MISSING"
                except OSError:
                    status = "MISSING"
            elif item.item_type == "URL":
                u = item.target.strip()
                status = "READY" if u.lower().startswith(URL_SCHEMES) else "INVALID"
            else:
                status = "将来対応（未実行）"

            layout_status = (
                "記憶済み"
                if item.layout is not None and item.layout.enabled
                else "未設定"
            )
            monitor_status = describe_monitor(item.layout)
            coord_status = describe_coordinates(item.layout)
            row = QTreeWidgetItem(
                [
                    "",
                    str(index),
                    type_label,
                    item.effective_display_name,
                    item.target or "（dropまたは追加ボタンで登録）",
                    item.role if item.item_type == "FOLDER" else "-",
                    "YES" if item.enabled else "NO",
                    item.risk_class,
                    layout_status,
                    monitor_status,
                    coord_status,
                    status,
                ]
            )
            row.setData(0, Qt.ItemDataRole.UserRole, item.item_id)
            row.setData(1, Qt.ItemDataRole.UserRole, item.item_id)

            if item.display_color:
                bg = QColor(item.display_color)
                if bg.isValid():
                    lum = 0.299 * bg.red() + 0.587 * bg.green() + 0.114 * bg.blue()
                    fg = QColor("#000000") if lum > 130 else QColor("#FFFFFF")
                    for col in range(12):
                        row.setBackground(col, QBrush(bg))
                        row.setForeground(col, QBrush(fg))

            self.folder_tree.addTopLevelItem(row)

            item_open_btn = QPushButton("▶")
            item_open_btn.setFixedSize(24, 20)
            item_open_btn.setToolTip("この項目だけ開く")
            item_open_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            item_open_btn.setStyleSheet(
                "QPushButton {"
                " font-size: 10px;"
                " font-weight: bold;"
                " padding: 0px;"
                " margin: 0px;"
                " border-radius: 3px;"
                "}"
            )
            item_open_btn.clicked.connect(
                lambda checked=False, i_id=item.item_id: self._open_item_by_id(i_id)
            )
            btn_container = QWidget()
            btn_container.setStyleSheet("background: transparent;")
            btn_layout = QHBoxLayout(btn_container)
            btn_layout.setContentsMargins(2, 1, 2, 1)
            btn_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            btn_layout.addWidget(item_open_btn)
            self.folder_tree.setItemWidget(row, 0, btn_container)

        matched_current_item = None
        for i in range(self.folder_tree.topLevelItemCount()):
            row_it = self.folder_tree.topLevelItem(i)
            i_id = str(row_it.data(0, Qt.ItemDataRole.UserRole))
            if i_id in selected_ids:
                row_it.setSelected(True)
            if i_id == current_id:
                matched_current_item = row_it
        if matched_current_item is not None:
            self.folder_tree.setCurrentItem(matched_current_item)

    def _on_project_selected(self, row: int) -> None:
        if row >= 0:
            self.service.record_selection_change(row)
        self.refresh_folders()

    # ----- folder registration -----------------------------------------

    def _existing_folder_targets(self, project: Project) -> list[str]:
        return [
            item.target
            for item in project.sorted_items()
            if item.item_type == "FOLDER" and item.target
        ]

    def _record_drop_count(self, reason_code: str, count: int) -> None:
        if count > 0:
            self.service.record_drop_event(reason_code, count)

    def _register_folder_paths(self, values: Iterable[str | os.PathLike[str]]) -> DropRegistrationSummary:
        project = self._selected_project()
        created_new_project = False
        if project is None:
            folders, duplicates, invalid = filter_folder_drop(values, existing=())
            if not folders:
                self._record_drop_count("DROP_NO_WORKSET", 1)
                self.statusBar().showMessage("作業セットを選択してください")
                return DropRegistrationSummary(failed_count=1, duplicate_count=duplicates, invalid_count=invalid)
            try:
                project = self.service.add_project("作業セット名未設定")
                created_new_project = True
            except (ConfigError, ValueError):
                self._record_drop_count("DROP_NO_WORKSET", 1)
                self.statusBar().showMessage("作業セットの自動生成に失敗しました")
                return DropRegistrationSummary(failed_count=1)
        else:
            folders, duplicates, invalid = filter_folder_drop(
                values,
                existing=self._existing_folder_targets(project),
            )

        registered = 0
        failed = 0
        for path in folders:
            try:
                label = path.name.strip() or f"Folder {len(project.slots) + registered + 1}"
                self.service.add_folder_item(
                    project.project_id,
                    os.fspath(path),
                    display_name=label,
                    enabled=True,
                )
                registered += 1
            except (ConfigError, OSError, ValueError):
                failed += 1

        self._record_drop_count("DROP_FOLDER_REGISTERED", registered)
        self._record_drop_count("DROP_DUPLICATE_SKIPPED", duplicates)
        self._record_drop_count("DROP_NON_FOLDER_SKIPPED", invalid)
        self._record_drop_count("DROP_REGISTER_FAILED", failed)
        summary = DropRegistrationSummary(registered, duplicates, invalid, failed)
        self.refresh_all()
        if created_new_project:
            for idx, p in enumerate(self.service.projects):
                if p.project_id == project.project_id:
                    self.project_list.setCurrentRow(idx)
                    break
            self.statusBar().showMessage(
                "新しい作業セットを作成しフォルダを登録しました（登録 %d / 重複 %d / 無効 %d）"
                % (registered, duplicates, invalid)
            )
        else:
            self.statusBar().showMessage(
                "drop登録: 登録 %d / 重複 %d / 無効 %d / 失敗 %d"
                % (registered, duplicates, invalid, failed)
            )
        return summary

    def _register_multi_items(self, values: Iterable[str | os.PathLike[str]]) -> DropRegistrationSummary:
        project = self._selected_project()
        created_new_project = False
        if project is None:
            items, duplicates, invalid = filter_workspace_drop(values, existing=())
            if not items:
                self._record_drop_count("DROP_NO_WORKSET", 1)
                self.statusBar().showMessage("作業セットを選択してください")
                return DropRegistrationSummary(failed_count=1, duplicate_count=duplicates, invalid_count=invalid)
            try:
                project = self.service.add_project("作業セット名未設定")
                created_new_project = True
            except (ConfigError, ValueError):
                self._record_drop_count("DROP_NO_WORKSET", 1)
                self.statusBar().showMessage("作業セットの自動生成に失敗しました")
                return DropRegistrationSummary(failed_count=1)
        else:
            items, duplicates, invalid = filter_workspace_drop(
                values,
                existing=[item.target for item in project.sorted_items() if item.target],
            )

        registered = 0
        failed = 0
        for item_type, target, display_name in items:
            try:
                self.service.add_item(
                    project.project_id,
                    item_type,
                    target=target,
                    display_name=display_name,
                    enabled=True,
                )
                registered += 1
                if item_type == "FOLDER":
                    self._record_drop_count("DROP_FOLDER_REGISTERED", 1)
                elif item_type == "FILE":
                    self._record_drop_count("DROP_FILE_REGISTERED", 1)
                elif item_type == "APPLICATION":
                    self._record_drop_count("DROP_APP_REGISTERED", 1)
                elif item_type == "URL":
                    self._record_drop_count("DROP_URL_REGISTERED", 1)
                elif item_type == "SHORTCUT":
                    self._record_drop_count("DROP_SHORTCUT_REGISTERED", 1)
                elif item_type == "ZIP_PACKAGE":
                    self._record_drop_count("DROP_ZIP_REGISTERED", 1)
                else:
                    self._record_drop_count("DROP_ITEM_REGISTERED", 1)
            except (ConfigError, OSError, ValueError):
                failed += 1

        self._record_drop_count("DROP_DUPLICATE_SKIPPED", duplicates)
        self._record_drop_count("DROP_NON_FOLDER_SKIPPED", invalid)
        self._record_drop_count("DROP_REGISTER_FAILED", failed)
        summary = DropRegistrationSummary(registered, duplicates, invalid, failed)
        self.refresh_all()
        if created_new_project:
            for idx, p in enumerate(self.service.projects):
                if p.project_id == project.project_id:
                    self.project_list.setCurrentRow(idx)
                    break
            self.statusBar().showMessage(
                "新しい作業セットを作成し項目を登録しました（登録 %d / 重複 %d / 無効 %d）"
                % (registered, duplicates, invalid)
            )
        else:
            self.statusBar().showMessage(
                "drop登録: 登録 %d / 重複 %d / 無効 %d / 失敗 %d"
                % (registered, duplicates, invalid, failed)
            )
        return summary

    @Slot(list)
    def _on_folders_dropped(self, values: list[str]) -> None:
        self._record_drop_count("DROP_EVENT_REACHED", 1)
        self._register_multi_items(values)

    def choose_folder(self) -> None:
        if self._selected_project() is None:
            self._record_drop_count("DROP_NO_WORKSET", 1)
            self.statusBar().showMessage("作業セットを選択してください")
            return
        chosen = QFileDialog.getExistingDirectory(self, "登録するフォルダを選択")
        if chosen:
            self._register_folder_paths([chosen])

    def choose_file(self) -> None:
        project = self._selected_project()
        if project is None:
            self.statusBar().showMessage("作業セットを選択してください")
            return
        chosen, _ = QFileDialog.getOpenFileName(self, "登録するファイルを選択")
        if chosen:
            path = Path(chosen)
            label = path.name.strip() or "File"
            self.service.add_file_item(project.project_id, os.fspath(path), display_name=label)
            self.refresh_all()
            self.statusBar().showMessage(f"ファイル {label} を登録しました。")

    def choose_application(self) -> None:
        project = self._selected_project()
        if project is None:
            self.statusBar().showMessage("作業セットを選択してください")
            return
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "登録するアプリケーションを選択",
            filter="アプリケーション (*.exe *.bat *.cmd);;すべてのファイル (*.*)",
        )
        if chosen:
            path = Path(chosen)
            label = path.stem.strip() or path.name.strip() or "App"
            self.service.add_app_item(project.project_id, os.fspath(path), display_name=label)
            self.refresh_all()
            self.statusBar().showMessage(f"アプリケーション {label} を登録しました。")

    def choose_url(self) -> None:
        project = self._selected_project()
        if project is None:
            self.statusBar().showMessage("作業セットを選択してください")
            return
        url, ok = QInputDialog.getText(
            self, "URLを追加", "登録するWeb URL:"
        )
        if not ok or not url.strip():
            return
        u = url.strip()
        parsed = u.split("?")[0].rstrip("/").split("/")[-1]
        label = parsed if parsed else u
        self.service.add_url_item(project.project_id, u, display_name=label)
        self.refresh_all()
        self.statusBar().showMessage(f"URL {label} を登録しました。")

    def choose_shortcut(self) -> None:
        project = self._selected_project()
        if project is None:
            self.statusBar().showMessage("作業セットを選択してください")
            return
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "登録するショートカットを選択",
            filter="ショートカット (*.lnk *.url);;すべてのファイル (*.*)",
        )
        if chosen:
            path = Path(chosen)
            label = path.stem.strip() or path.name.strip() or "Shortcut"
            self.service.add_shortcut_item(project.project_id, os.fspath(path), display_name=label)
            self.refresh_all()
            self.statusBar().showMessage(f"ショートカット {label} を登録しました。")

    def choose_zip(self) -> None:
        project = self._selected_project()
        if project is None:
            self.statusBar().showMessage("作業セットを選択してください")
            return
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "登録するZIP作業パッケージを選択",
            filter="ZIPパッケージ (*.zip);;すべてのファイル (*.*)",
        )
        if chosen:
            path = Path(chosen)
            label = path.stem.strip() or "ZIP"
            self.service.add_zip_item(project.project_id, os.fspath(path), display_name=label)
            self.refresh_all()
            self.statusBar().showMessage(f"ZIP作業パッケージ {label} を登録しました。")

    def _open_item_by_id(self, item_id: str) -> None:
        if not item_id:
            return
        project = self._selected_project()
        if project is None:
            return
        ws_item = next((it for it in project.items if it.item_id == str(item_id)), None)
        if ws_item is None:
            return

        if ws_item.item_type == "ZIP_PACKAGE":
            self._run_zip_workflow(project.project_id, ws_item)
        else:
            self._open_single_item(project.project_id, str(item_id))

    def _on_item_double_clicked(self, tree_item: QTreeWidgetItem, column: int) -> None:
        item_id = tree_item.data(0, Qt.ItemDataRole.UserRole)
        if item_id:
            self._open_item_by_id(str(item_id))

    def _open_single_item(self, project_id: str, item_id: str) -> None:
        self._start_operation(lambda: self.service.open_item(project_id, item_id), "単一項目OPEN")

    def _run_zip_workflow(self, project_id: str, item: WorkspaceItem) -> None:
        zip_path = Path(item.target)
        if not zip_path.is_file():
            QMessageBox.warning(self, "ZIPファイルが見つかりません", "指定されたZIPファイルが存在しません。")
            return

        preflight = preflight_zip(zip_path)
        if not preflight.ok:
            QMessageBox.critical(
                self,
                "ZIP検証エラー",
                f"安全検証によりZIPの展開を中止しました（{preflight.reason_code}）。",
            )
            return

        extract_res = extract_zip_safely(zip_path)
        if not extract_res.ok:
            QMessageBox.critical(
                self,
                "展開失敗",
                f"ZIPの展開に失敗しました（{extract_res.reason_code}）。",
            )
            return

        if extract_res.launcher_path is not None:
            launcher_name = extract_res.launcher_path.name
            answer = QMessageBox.question(
                self,
                "ZIP作業パッケージの実行確認",
                f"ZIP: {item.effective_display_name}\n\n"
                f"展開が完了しました。\n"
                f"同梱のランチャー '{launcher_name}' を実行しますか？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if answer == QMessageBox.StandardButton.Yes:
                launch_res = launch_bat_async(extract_res.launcher_path)
                if launch_res.ok:
                    self.statusBar().showMessage(f"ランチャー '{launcher_name}' を起動しました。")
                else:
                    QMessageBox.warning(
                        self,
                        "起動失敗",
                        f"ランチャーの起動に失敗しました（{launch_res.reason_code}）。",
                    )
            else:
                self.statusBar().showMessage("ランチャー実行をキャンセルしました。展開先フォルダを保持しています。")
        else:
            if extract_res.destination_dir is not None:
                self.service.adapter.open_folder(extract_res.destination_dir)
                self.statusBar().showMessage("ランチャーは見つかりませんでした。展開先フォルダを開きました。")
        self.refresh_folders()

    def add_empty_folder(self) -> None:
        project = self._selected_project()
        if project is None:
            return
        try:
            item = self.service.add_folder_item(project.project_id, "", enabled=False)
        except (ConfigError, ValueError):
            self.statusBar().showMessage("登録フォルダを追加できませんでした")
            return
        self.refresh_all()
        self._select_item(item.item_id)
        self.statusBar().showMessage("空の登録フォルダを追加しました。フォルダを選択してください。")

    # ----- workset and folder editing ----------------------------------

    def _select_item(self, item_id: str) -> None:
        for index in range(self.folder_tree.topLevelItemCount()):
            row = self.folder_tree.topLevelItem(index)
            if str(row.data(0, Qt.ItemDataRole.UserRole)) == item_id:
                self.folder_tree.setCurrentItem(row)
                return

    def add_project(self) -> None:
        name, ok = QInputDialog.getText(self, "作業セット追加", "作業セット名:")
        if not ok:
            return
        try:
            project = self.service.add_project(name)
        except (ConfigError, ValueError):
            QMessageBox.critical(self, "追加できません", "作業セット登録を保存できませんでした。")
            return
        self.refresh_all()
        display = project.display_name if project.display_name else str(project.order + 1)
        self.statusBar().showMessage(f"作業セット {display} を追加しました。")

    def rename_project(self) -> None:
        selected_items = self.project_list.selectedItems()
        if len(selected_items) > 1:
            self.statusBar().showMessage("名前変更は1件選択時のみ行えます。")
            return
        project = self._selected_project()
        if project is None:
            return
        name, ok = QInputDialog.getText(
            self, "作業セット名変更", "作業セット名:", text=project.display_name
        )
        if not ok:
            return
        try:
            self.service.rename_project(project.project_id, name)
        except (ConfigError, ValueError):
            QMessageBox.critical(self, "保存できません", "表示名を保存できませんでした。")
            return
        self.refresh_all()
        self.statusBar().showMessage("作業セット名を更新しました。")

    def delete_project(self) -> None:
        selected_items = self.project_list.selectedItems()
        if len(selected_items) > 1:
            self.statusBar().showMessage("作業セット削除は1件ずつ行ってください。")
            return
        project = self._selected_project()
        if project is None:
            return
        answer = QMessageBox.question(
            self,
            "作業セット削除",
            "登録情報だけを削除します。実フォルダは削除しません。続けますか？",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.service.delete_project(project.project_id)
        except (ConfigError, KeyError):
            QMessageBox.critical(self, "削除できません", "登録情報を更新できませんでした。")
            return
        self.refresh_all()
        self.statusBar().showMessage("作業セット登録を削除しました。実フォルダは変更していません。")

    def change_display_name(self) -> None:
        project = self._selected_project()
        item = self._selected_item()
        if project is None or item is None:
            return
        name, ok = QInputDialog.getText(
            self, "表示名変更", "登録項目の表示名:", text=item.effective_display_name
        )
        if not ok:
            return
        try:
            self.service.update_item(project.project_id, item.item_id, display_name=name.strip())
        except (ConfigError, KeyError, ValueError):
            QMessageBox.critical(self, "保存できません", "表示名を保存できませんでした。")
            return
        self.refresh_all()

    def change_role(self) -> None:
        project = self._selected_project()
        item = self._selected_item()
        if project is None or item is None or item.item_type != "FOLDER":
            return
        role, ok = QInputDialog.getItem(
            self, "Role変更", "Role:", list(ROLE_CHOICES), current=ROLE_CHOICES.index(item.role), editable=False
        )
        if not ok:
            return
        try:
            self.service.update_item(project.project_id, item.item_id, role=role)
        except (ConfigError, KeyError, ValueError):
            QMessageBox.critical(self, "保存できません", "Roleを保存できませんでした。")
            return
        self.refresh_all()

    def toggle_enabled(self) -> None:
        project = self._selected_project()
        item = self._selected_item()
        if project is None or item is None:
            return
        try:
            self.service.update_item(project.project_id, item.item_id, enabled=not item.enabled)
        except (ConfigError, KeyError, ValueError):
            QMessageBox.critical(self, "保存できません", "Enabled状態を保存できませんでした。")
            return
        self.refresh_all()

    def move_item(self, direction: int) -> None:
        project = self._selected_project()
        item = self._selected_item()
        if project is None or item is None:
            return
        try:
            self.service.move_item(project.project_id, item.item_id, direction)
        except (ConfigError, KeyError, ValueError):
            QMessageBox.critical(self, "並べ替えできません", "登録項目の順番を保存できませんでした。")
            return
        self.refresh_all()
        self._select_item(item.item_id)

    def delete_item(self) -> None:
        selected_rows = self.folder_tree.selectedItems()
        if len(selected_rows) > 1:
            self.statusBar().showMessage(
                f"誤削除防止: {len(selected_rows)} 件が選択されています。削除は1件ずつ行ってください。"
            )
            return
        project = self._selected_project()
        item = self._selected_item()
        if project is None or item is None:
            return
        answer = QMessageBox.question(
            self,
            "登録項目を削除",
            "登録情報だけを削除し、実フォルダは削除しません。続けますか？",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.service.remove_item(project.project_id, item.item_id)
        except (ConfigError, KeyError, ValueError):
            QMessageBox.critical(self, "削除できません", "登録項目を削除できませんでした。")
            return
        self.refresh_all()
        self.statusBar().showMessage("登録情報だけを削除しました。実フォルダは変更していません。")

    def delete_folder(self) -> None:
        """Compatibility alias for delete_item."""
        self.delete_item()

    # ----- non-blocking workspace actions ------------------------------

    def _start_operation(self, task: Callable[[], OperationResult], label: str) -> bool:
        if self._busy:
            self.statusBar().showMessage("前の操作が完了するまでお待ちください。")
            return False
        self._busy = True
        self.statusBar().showMessage(f"{label}中…")
        operation = _Operation(task)
        self._active_operation = operation
        operation.signals.finished.connect(self._operation_finished)
        operation.signals.failed.connect(self._operation_failed)
        self._thread_pool.start(operation)
        return True

    @Slot(object)
    def _operation_finished(self, result: object) -> None:
        self._busy = False
        self._active_operation = None
        if isinstance(result, OperationResult):
            reasons = ", ".join(result.reason_codes) if result.reason_codes else "なし"
            self.statusBar().showMessage(
                f"{result.action}: 成功 {result.success_count} / 失敗 {result.failure_count} / "
                f"safe-skip {result.safe_skip_count} / 配置適用 {result.layout_apply_ok_count} "
                f"（理由: {reasons}）"
            )
        else:
            self.statusBar().showMessage("操作が完了しました。")
        self.refresh_all()

    @Slot(str)
    def _operation_failed(self, reason_code: str) -> None:
        self._busy = False
        self._active_operation = None
        self.statusBar().showMessage(f"操作に失敗しました（固定理由コード: {reason_code}）。")
        self.refresh_all()

    def open_workspace(self) -> None:
        project_id = self._selected_project_id()
        if project_id:
            self._start_operation(lambda: self.service.open_workspace(project_id), "OPEN")

    def close_workspace(self) -> None:
        project_id = self._selected_project_id()
        if project_id:
            self._start_operation(lambda: self.service.close_workspace(project_id), "CLOSE")

    def switch_project(self) -> None:
        row = self.project_list.currentRow()
        if row >= 0:
            self._start_operation(lambda: self.service.switch_project(row), "作業セット切替")

    def remember_layout(self) -> None:
        project_id = self._selected_project_id()
        if project_id:
            self._start_operation(lambda: self.service.remember_layout(project_id), "配置記憶")

    def reset_layout(self) -> None:
        project_id = self._selected_project_id()
        if not project_id:
            return
        item = self._selected_item()
        item_id = item.item_id if item is not None and item.item_type == "FOLDER" else None
        if item_id is None:
            answer = QMessageBox.question(
                self,
                "配置を解除",
                "この作業セットのFolder配置記憶をすべて解除しますか？登録Folderは削除しません。",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        self._start_operation(
            lambda: self.service.reset_layout(project_id, item_id),
            "配置解除",
        )

    # ----- Trouble Recorder --------------------------------------------

    def toggle_trouble_recording(self) -> None:
        if self.service.trouble_recorder.running:
            self.stop_trouble_recording()
        else:
            self.start_trouble_recording()

    def start_trouble_recording(self) -> None:
        if self.service.trouble_recorder.running:
            return
        self.service.start_trouble_recording()
        self._trouble_review_available = False
        self.trouble_button.setText("トラブル記録終了")
        self.trouble_review_button.setEnabled(False)
        self.statusBar().showMessage("トラブル記録中… 通常操作後に同じボタンで終了してください。")
        self._trouble_timer.start()

    def stop_trouble_recording(self) -> None:
        if not self.service.trouble_recorder.running:
            return
        self.service.stop_trouble_recording()
        self._trouble_timer.stop()
        self._trouble_review_available = True
        self.trouble_button.setText("トラブル記録開始")
        self.trouble_review_button.setEnabled(True)
        self.statusBar().showMessage("トラブル記録を終了しました。内容を確認できます。")
        self.show_trouble_preview()

    def _update_trouble_status(self) -> None:
        status = self.service.trouble_status()
        if not bool(status["running"]):
            self._trouble_timer.stop()
            return
        self.statusBar().showMessage(
            "トラブル記録中… 経過 %d 秒 / events %d / dropped %d"
            % (
                int(status["elapsed_ms"]) // 1000,
                int(status["event_count"]),
                int(status["dropped_count"]),
            )
        )

    def review_trouble_recording(self) -> None:
        if self._trouble_review_available:
            self.show_trouble_preview()

    def show_trouble_preview(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("トラブル記録を確認")
        dialog.resize(820, 620)
        layout = QVBoxLayout(dialog)
        text = QTextEdit()
        text.setReadOnly(True)
        privacy = QLabel()
        buttons = QHBoxLayout()
        refresh = QPushButton("この記録を確認")
        copy = QPushButton("この記録をコピー")
        close = QPushButton("閉じる")
        buttons.addWidget(refresh)
        buttons.addWidget(privacy)
        buttons.addStretch(1)
        buttons.addWidget(copy)
        buttons.addWidget(close)
        layout.addWidget(text, 1)
        layout.addLayout(buttons)

        def refresh_preview() -> None:
            passed, payload, _reasons = self.service.trouble_prepare_copy()
            text.setPlainText(payload)
            privacy.setText("Privacy self-check: PASS" if passed else "Privacy self-check: FAIL")

        def copy_preview() -> None:
            passed, payload, _reasons = self.service.trouble_prepare_copy()
            if not passed:
                self.statusBar().showMessage("コピー禁止: privacy self-check FAIL")
                return
            clipboard = QApplication.clipboard()
            if clipboard is None:
                self.statusBar().showMessage("コピーに失敗しました。固定理由コード: CLIPBOARD_COPY_FAILED")
                return
            clipboard.setText(payload)
            self.statusBar().showMessage("トラブル記録をクリップボードへコピーしました。")

        refresh.clicked.connect(refresh_preview)
        copy.clicked.connect(copy_preview)
        close.clicked.connect(dialog.close)
        refresh_preview()
        dialog.show()

    # ----- ITPC Work Cassette (V1) -------------------------------------------

    def handle_itpc_package(self, package_path_str: str) -> None:
        """Process dropped or selected ITPC work package."""
        if self._itpc_busy:
            QMessageBox.warning(
                self,
                "ITPC実行中",
                "現在別のITPC作業カセットを実行中です。完了までお待ちください。",
            )
            return

        pkg_path = Path(package_path_str).resolve()
        if not pkg_path.is_file():
            QMessageBox.warning(self, "エラー", f"ファイルが見つかりません:\n{package_path_str}")
            return

        preflight = inspect_itpc_package(pkg_path)
        if not preflight.ok or preflight.manifest is None:
            QMessageBox.warning(
                self,
                "ITPC受取拒否",
                f"有効なITPC作業カセットではありません。\n\n理由: {preflight.error_message}\n(コード: {preflight.reason_code})",
            )
            return

        manifest = preflight.manifest
        current_project = self._selected_project()
        target_dir, resolve_reason = resolve_itpc_target_dir(current_project, manifest.target_policy)

        # D_DEV_REQUIRED かつ D_DEV_RESOLVED でない場合、展開は行ってもよいが entrypoint は実行しない
        if manifest.target_policy == "D_DEV_REQUIRED" and resolve_reason != "D_DEV_RESOLVED":
            try:
                work_dir, m = extract_itpc_package(pkg_path)
            except Exception:
                work_dir = None
            reason_msg = D_DEV_REASON_MESSAGES.get(resolve_reason, resolve_reason)
            res = ItpcRunResult(
                ok=False,
                exit_code=-10,
                status="BLOCKED",
                title=manifest.title,
                package_id=manifest.package_id,
                entrypoint=manifest.entrypoint,
                output_preview=(
                    "【実行中止】D開発Projectを解決できないため、安全のために実行を停止しました。\n\n"
                    f"理由: {reason_msg}\n"
                    f"(コード: {resolve_reason})\n\n"
                    "対処: D開発Folderを1つだけ設定してください。"
                ),
                work_dir=work_dir,
                target_dir=None,
                target_policy=manifest.target_policy,
                reason_code=resolve_reason,
                error_message=reason_msg,
            )
            self._on_itpc_finished(res)
            return

        self._itpc_busy = True
        status_msg = f"📦 ITPC作業カセット実行中: {manifest.title}..."
        if manifest.target_policy == "NONE":
            status_msg += " [Project非依存]"
        elif target_dir:
            status_msg += f" ➜ [{target_dir.name}]"
        self.statusBar().showMessage(status_msg)

        def _worker() -> None:
            try:
                work_dir, m = extract_itpc_package(pkg_path)
                res = execute_itpc_entrypoint(
                    work_dir,
                    m,
                    target_dir=target_dir,
                    target_policy=manifest.target_policy,
                )
            except Exception as exc:
                res = ItpcRunResult(
                    ok=False,
                    exit_code=-99,
                    status="ERROR",
                    title=manifest.title,
                    package_id=manifest.package_id,
                    entrypoint=manifest.entrypoint,
                    output_preview=f"展開または実行例外: {exc}",
                    work_dir=None,
                    target_dir=target_dir,
                    target_policy=manifest.target_policy,
                    error_message=str(exc),
                )
            self.itpc_finished.emit(res)


        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()

    @Slot(object)
    def _on_itpc_finished(self, result: ItpcRunResult) -> None:
        self._itpc_busy = False
        status_desc = "成功" if result.ok else f"終了コード {result.exit_code}"
        self.statusBar().showMessage(f"📦 ITPC作業完了: {result.title} ({status_desc})")

        dialog = ItpcResultDialog(result, self)
        dialog.exec()

    def _on_itpc_select_file(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "ITPC作業パッケージを選択",
            "",
            "ITPC Packages (*.zip *.itpcpkg);;ZIP Files (*.zip);;All Files (*.*)",
        )
        if file_path:
            self.handle_itpc_package(file_path)

    def closeEvent(self, event: QCloseEvent) -> None:
        # Application exit never closes Explorer implicitly.
        self.service.close_for_application_exit()
        event.accept()


def main(argv: list[str] | None = None) -> int:
    app = QApplication(argv or sys.argv)
    icon = load_app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)
    try:
        window = ControlTowerWindow()
        if not icon.isNull():
            window.setWindowIcon(icon)
    except ConfigError:
        QMessageBox.critical(
            None,
            "設定を読み込めません",
            "local configを読み込めませんでした。固定理由コードを確認してください。",
        )
        return 1
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ControlTowerWindow",
    "DropRegistrationSummary",
    "FolderDropTree",
    "filter_folder_drop",
    "load_app_icon",
    "main",
    "normalize_path_key",
    "pyside6_version",
]
