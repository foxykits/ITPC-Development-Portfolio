"""Tkinter UI entry point for 作業台フォルダツール V0.1."""

from __future__ import annotations

from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Callable

from .config_store import ConfigError, ConfigStore
from .constants import APP_NAME, APP_VERSION, ROLE_CHOICES
from .drop_adapter import TkinterSafeDropAdapter
from .models import Project, WorkspaceItem
from .workspace import OperationResult, WorkspaceService


FONT_FAMILY = "Yu Gothic UI"


class FolderToolApp(tk.Tk):
    """Human-facing desktop UI; long Explorer work runs off the Tk thread."""

    def __init__(self, service: WorkspaceService | None = None) -> None:
        super().__init__()
        self.title(f"{APP_NAME} {APP_VERSION}")
        self.geometry("1100x720")
        self.minsize(860, 560)
        self.service = service or WorkspaceService()
        self._busy = False
        self._result_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._trouble_review_available = False
        self._trouble_button: ttk.Button | None = None
        self._trouble_review_button: ttk.Button | None = None
        self._set_title_var = tk.StringVar(value="作業セットを選択してください")
        self._drop_status_var = tk.StringVar(value="D&D方式を監査中…")
        self.drop_adapter = TkinterSafeDropAdapter()
        self._build_widgets()
        self.refresh_all()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_widgets(self) -> None:
        style = ttk.Style(self)
        style.configure(".", font=(FONT_FAMILY, 10))
        style.configure("Treeview", font=(FONT_FAMILY, 10), rowheight=26)
        style.configure("Treeview.Heading", font=(FONT_FAMILY, 10, "bold"))
        self.columnconfigure(0, weight=1)
        self.columnconfigure(1, weight=3)
        self.rowconfigure(1, weight=1)

        header = ttk.Frame(self, padding=10)
        header.grid(row=0, column=0, columnspan=2, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(
            header, text=f"{APP_NAME}  {APP_VERSION}", font=(FONT_FAMILY, 16, "bold")
        ).grid(row=0, column=0, sticky="w")
        self._trouble_button = ttk.Button(
            header, text="トラブル記録開始", command=self.toggle_trouble_recording
        )
        self._trouble_button.grid(row=0, column=1, padx=4)
        self._trouble_review_button = ttk.Button(
            header,
            text="この記録を確認",
            command=self.review_trouble_recording,
            state="disabled",
        )
        self._trouble_review_button.grid(row=0, column=2, padx=4)
        ttk.Button(header, text="About", command=self.show_about).grid(
            row=0, column=3, padx=4
        )

        projects_frame = ttk.LabelFrame(self, text="作業セット一覧（番号が第一識別子）", padding=8)
        projects_frame.grid(row=1, column=0, sticky="nsew", padx=(10, 5), pady=(0, 10))
        projects_frame.rowconfigure(0, weight=1)
        projects_frame.columnconfigure(0, weight=1)
        self.project_list = tk.Listbox(
            projects_frame,
            exportselection=False,
            font=(FONT_FAMILY, 15),
            activestyle="dotbox",
        )
        self.project_list.grid(row=0, column=0, sticky="nsew")
        project_scroll = ttk.Scrollbar(
            projects_frame, orient="vertical", command=self.project_list.yview
        )
        project_scroll.grid(row=0, column=1, sticky="ns")
        self.project_list.configure(yscrollcommand=project_scroll.set)
        self.project_list.bind("<<ListboxSelect>>", self._on_project_selected)

        project_buttons = ttk.Frame(projects_frame)
        project_buttons.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        for index in range(2):
            project_buttons.columnconfigure(index, weight=1)
        ttk.Button(project_buttons, text="作業セット追加", command=self.add_project).grid(
            row=0, column=0, sticky="ew", padx=2, pady=2
        )
        ttk.Button(project_buttons, text="作業セット名変更", command=self.rename_project).grid(
            row=0, column=1, sticky="ew", padx=2, pady=2
        )
        ttk.Button(project_buttons, text="作業セット削除", command=self.delete_project).grid(
            row=1, column=0, sticky="ew", padx=2, pady=2
        )
        ttk.Button(project_buttons, text="この作業セットへ切り替える", command=self.switch_project).grid(
            row=1, column=1, sticky="ew", padx=2, pady=2
        )

        workspace_frame = ttk.LabelFrame(self, text="登録フォルダ", padding=8)
        workspace_frame.grid(row=1, column=1, sticky="nsew", padx=(5, 10), pady=(0, 10))
        workspace_frame.rowconfigure(2, weight=1)
        workspace_frame.columnconfigure(0, weight=1)
        ttk.Label(
            workspace_frame,
            textvariable=self._set_title_var,
            font=(FONT_FAMILY, 14, "bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        drop_frame = ttk.Frame(workspace_frame, padding=(4, 2))
        drop_frame.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        drop_frame.columnconfigure(0, weight=1)
        ttk.Label(
            drop_frame,
            text="ここへフォルダをドロップ",
            font=(FONT_FAMILY, 12, "bold"),
        ).grid(row=0, column=0, sticky="w")
        ttk.Label(drop_frame, textvariable=self._drop_status_var).grid(
            row=1, column=0, sticky="w"
        )
        ttk.Button(
            drop_frame,
            text="安全な代替: フォルダを選択して登録",
            command=self.choose_folder,
        ).grid(row=0, column=1, rowspan=2, padx=(8, 0))
        drop_audit = self.drop_adapter.install(drop_frame, self._on_drop_targets)
        self._drop_status_var.set(drop_audit.detail)

        columns = (
            "order",
            "type",
            "label",
            "target",
            "role",
            "enabled",
            "risk",
            "layout",
            "status",
        )
        self.slot_tree = ttk.Treeview(
            workspace_frame, columns=columns, show="headings", selectmode="browse"
        )
        headings = {
            "order": "順序",
            "type": "種類",
            "label": "表示名",
            "target": "対象",
            "role": "Role",
            "enabled": "Enabled",
            "risk": "危険度",
            "layout": "配置",
            "status": "Status",
        }
        widths = {
            "order": 55,
            "type": 120,
            "label": 180,
            "target": 360,
            "role": 100,
            "enabled": 80,
            "risk": 155,
            "layout": 90,
            "status": 100,
        }
        for column in columns:
            self.slot_tree.heading(column, text=headings[column])
            self.slot_tree.column(column, width=widths[column], anchor="w")
        self.slot_tree.grid(row=2, column=0, sticky="nsew")
        slot_scroll = ttk.Scrollbar(
            workspace_frame, orient="vertical", command=self.slot_tree.yview
        )
        slot_scroll.grid(row=2, column=1, sticky="ns")
        self.slot_tree.configure(yscrollcommand=slot_scroll.set)

        slot_buttons = ttk.Frame(workspace_frame)
        slot_buttons.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        for index in range(4):
            slot_buttons.columnconfigure(index, weight=1)
        ttk.Button(slot_buttons, text="＋ フォルダを追加", command=self.add_slot).grid(
            row=0, column=0, sticky="ew", padx=2, pady=2
        )
        ttk.Button(slot_buttons, text="フォルダを選択して登録", command=self.choose_folder).grid(
            row=0, column=1, sticky="ew", padx=2, pady=2
        )
        ttk.Button(slot_buttons, text="表示名変更", command=self.change_display_name).grid(
            row=0, column=2, sticky="ew", padx=2, pady=2
        )
        ttk.Button(slot_buttons, text="Role変更", command=self.change_role).grid(
            row=0, column=3, sticky="ew", padx=2, pady=2
        )
        ttk.Button(slot_buttons, text="Enabled切替", command=self.toggle_slot).grid(
            row=1, column=0, sticky="ew", padx=2, pady=2
        )
        ttk.Button(slot_buttons, text="▲ 上へ", command=lambda: self.move_slot(-1)).grid(
            row=1, column=1, sticky="ew", padx=2, pady=2
        )
        ttk.Button(
            slot_buttons, text="▼ 下へ", command=lambda: self.move_slot(1)
        ).grid(row=1, column=2, sticky="ew", padx=2, pady=2)
        ttk.Button(slot_buttons, text="フォルダを削除", command=self.remove_slot).grid(
            row=1, column=3, sticky="ew", padx=2, pady=2
        )
        ttk.Button(
            slot_buttons, text="全部開く", command=self.open_workspace
        ).grid(row=2, column=0, columnspan=2, sticky="ew", padx=2, pady=2)
        ttk.Button(
            slot_buttons, text="安全に閉じる", command=self.close_workspace
        ).grid(row=2, column=2, sticky="ew", padx=2, pady=2)
        ttk.Button(
            slot_buttons,
            text="この作業セットへ切り替える",
            command=self.switch_project,
        ).grid(row=2, column=3, sticky="ew", padx=2, pady=2)
        ttk.Button(
            slot_buttons,
            text="現在の配置を記憶",
            command=self.remember_layout,
        ).grid(row=3, column=0, columnspan=2, sticky="ew", padx=2, pady=2)
        ttk.Button(
            slot_buttons,
            text="配置を解除",
            command=self.reset_layout,
        ).grid(row=3, column=2, columnspan=2, sticky="ew", padx=2, pady=2)
        ttk.Button(
            slot_buttons,
            text="D → C APP更新（CAUTION・準備中）",
            state="disabled",
        ).grid(row=4, column=0, columnspan=4, sticky="ew", padx=2, pady=(6, 2))

        self.status_var = tk.StringVar(value="準備完了")
        ttk.Label(self, textvariable=self.status_var, relief="sunken", anchor="w").grid(
            row=2, column=0, columnspan=2, sticky="ew", padx=10, pady=(0, 10)
        )

    # ----- selection and rendering ----------------------------------------

    def _on_project_selected(self, _event: object) -> None:
        self.refresh_slots()
        self.service.record_selection_change(self._selected_project_index())

    def _selected_project_index(self) -> int | None:
        selected = self.project_list.curselection()
        if selected:
            return int(selected[0])
        return self.service.active_index

    def _selected_project(self) -> Project | None:
        index = self._selected_project_index()
        projects = self.service.projects
        if index is None or not 0 <= index < len(projects):
            return None
        return projects[index]

    def _selected_item_id(self) -> str | None:
        selected = self.slot_tree.selection()
        if not selected:
            return None
        item_id = selected[0]
        return item_id.removeprefix("item-") if item_id.startswith("item-") else None

    def _selected_item(self) -> WorkspaceItem | None:
        project = self._selected_project()
        item_id = self._selected_item_id()
        if project is None or item_id is None:
            return None
        try:
            return project.find_item(item_id)
        except KeyError:
            return None

    def _selected_slot_number(self) -> int | None:
        item = self._selected_item()
        project = self._selected_project()
        if item is None or project is None or item.item_type != "FOLDER":
            return None
        slot = next((slot for slot in project.slots if slot.item_id == item.item_id), None)
        return None if slot is None else slot.slot_number

    def refresh_all(self) -> None:
        self.refresh_projects()
        self.refresh_slots()

    def refresh_projects(self) -> None:
        projects = self.service.projects
        active_index = self.service.active_index
        selected_index = self._selected_project_index()
        self.project_list.delete(0, "end")
        for index, project in enumerate(projects):
            marker = "  [現在の作業セット]" if index == active_index else ""
            self.project_list.insert("end", f"{index + 1}. {project.display_name}{marker}")
        if projects:
            target = selected_index if selected_index is not None and selected_index < len(projects) else 0
            self.project_list.selection_set(target)
            self.project_list.see(target)
        else:
            self._set_title_var.set("作業セットを選択してください")

    def refresh_slots(self) -> None:
        for item in self.slot_tree.get_children():
            self.slot_tree.delete(item)
        project = self._selected_project()
        if project is None:
            self._set_title_var.set("作業セットを選択してください")
            return
        self._set_title_var.set(f"作業セット: {project.display_name}")
        for index, item in enumerate(project.sorted_items(), start=1):
            if item.item_type == "FOLDER":
                if not item.target:
                    status = "未登録"
                else:
                    try:
                        status = "READY" if Path(item.target).is_dir() else "MISSING"
                    except OSError:
                        status = "MISSING"
            else:
                status = "将来対応（未実行）"
            layout_status = (
                "記憶済み"
                if item.item_type == "FOLDER" and item.layout is not None and item.layout.enabled
                else "未設定"
            )
            self.slot_tree.insert(
                "",
                "end",
                iid=f"item-{item.item_id}",
                values=(
                    index,
                    item.item_type,
                    item.effective_display_name,
                    item.target or "（dropまたはフォルダ選択で登録）",
                    item.role if item.item_type == "FOLDER" else "-",
                    "YES" if item.enabled else "NO",
                    item.risk_class,
                    layout_status,
                    status,
                ),
            )

    def _on_drop_targets(self, targets: object) -> None:
        """Future backend callback; current adapter never invokes it."""

        if not isinstance(targets, (list, tuple)):
            return
        project = self._selected_project()
        if project is None:
            return
        registered = 0
        for target in targets:
            if not isinstance(target, str):
                continue
            path = Path(target)
            try:
                if path.is_dir():
                    self.service.add_folder_item(project.project_id, str(path), enabled=True)
                    registered += 1
            except (OSError, ValueError, ConfigError):
                continue
        self.refresh_all()
        self.status_var.set(
            f"drop登録: フォルダ {registered} 件（FILE/URL等は次工程）"
        )

    # ----- Project and Slot actions ---------------------------------------

    def add_project(self) -> None:
        name = simpledialog.askstring("作業セット追加", "作業セット名:", parent=self)
        if name is None:
            return
        try:
            project = self.service.add_project(name)
        except (ValueError, ConfigError):
            messagebox.showerror("追加できません", "作業セット登録を保存できませんでした。", parent=self)
            return
        self.refresh_all()
        self.status_var.set(f"作業セット {project.display_name} を追加しました。")

    def rename_project(self) -> None:
        project = self._selected_project()
        if project is None:
            return
        name = simpledialog.askstring(
            "作業セット名変更", "作業セット名:", initialvalue=project.display_name, parent=self
        )
        if name is None:
            return
        try:
            self.service.rename_project(project.project_id, name)
        except (ValueError, ConfigError):
            messagebox.showerror("保存できません", "表示名を保存できませんでした。", parent=self)
            return
        self.refresh_all()
        self.status_var.set("表示名を更新しました。")

    def delete_project(self) -> None:
        project = self._selected_project()
        if project is None:
            return
        if not messagebox.askyesno(
            "作業セット削除", "登録情報だけを削除します。実フォルダは削除しません。続けますか？", parent=self
        ):
            return
        try:
            self.service.delete_project(project.project_id)
        except (KeyError, ConfigError):
            messagebox.showerror("削除できません", "登録情報を更新できませんでした。", parent=self)
            return
        self.refresh_all()
        self.status_var.set("作業セット登録を削除しました。実フォルダは変更していません。")

    def add_slot(self) -> None:
        project = self._selected_project()
        if project is None:
            return
        try:
            slot = self.service.add_slot(project.project_id)
        except (ValueError, ConfigError):
            messagebox.showerror("追加できません", "登録フォルダを追加できませんでした。", parent=self)
            return
        self.refresh_all()
        self.slot_tree.selection_set(f"item-{slot.item_id}")
        self.status_var.set("登録フォルダを追加しました。フォルダ選択で登録してください。")

    def choose_folder(self) -> None:
        project = self._selected_project()
        if project is None:
            return
        chosen = filedialog.askdirectory(title="登録するフォルダを選択", mustexist=True, parent=self)
        if not chosen:
            return
        item = self._selected_item()
        try:
            if item is not None and item.item_type == "FOLDER" and not item.target:
                self.service.update_item(
                    project.project_id, item.item_id, target=chosen, enabled=True
                )
                selected_id = item.item_id
            else:
                registered = self.service.add_folder_item(
                    project.project_id, chosen, enabled=True
                )
                selected_id = registered.item_id
        except (KeyError, ConfigError, ValueError):
            messagebox.showerror("保存できません", "登録フォルダを保存できませんでした。", parent=self)
            return
        self.refresh_all()
        self.slot_tree.selection_set(f"item-{selected_id}")
        self.status_var.set("登録フォルダを保存しました。")

    def change_display_name(self) -> None:
        project = self._selected_project()
        item = self._selected_item()
        if project is None or item is None:
            return
        display_name = simpledialog.askstring(
            "表示名変更",
            "作業セットメンバーの表示名:",
            initialvalue=item.effective_display_name,
            parent=self,
        )
        if display_name is None:
            return
        try:
            self.service.update_item(
                project.project_id, item.item_id, display_name=display_name.strip()
            )
        except (KeyError, ConfigError, ValueError):
            messagebox.showerror("保存できません", "表示名を保存できませんでした。", parent=self)
            return
        self.refresh_all()
        self.status_var.set("登録フォルダの表示名を更新しました。")

    def change_role(self) -> None:
        project = self._selected_project()
        item = self._selected_item()
        if project is None or item is None or item.item_type != "FOLDER":
            return
        role = simpledialog.askstring(
            "Role変更",
            "Role（D_DEV / D_RELEASE / C_PROD / OTHER）:",
            initialvalue=item.role,
            parent=self,
        )
        if role is None:
            return
        role = role.strip().upper()
        if role not in ROLE_CHOICES:
            messagebox.showerror("Role不正", "指定された4種類から選択してください。", parent=self)
            return
        try:
            self.service.update_item(project.project_id, item.item_id, role=role)
        except (KeyError, ConfigError, ValueError):
            messagebox.showerror("保存できません", "Roleを保存できませんでした。", parent=self)
            return
        self.refresh_all()

    def move_slot(self, direction: int) -> None:
        project = self._selected_project()
        item = self._selected_item()
        if project is None or item is None:
            return
        ordered = project.sorted_items()
        current_index = next(
            (index for index, candidate in enumerate(ordered) if candidate.item_id == item.item_id),
            None,
        )
        if current_index is None:
            return
        neighbor_index = current_index + direction
        if not 0 <= neighbor_index < len(ordered):
            return
        try:
            self.service.move_item(project.project_id, item.item_id, direction)
        except (KeyError, ConfigError, ValueError):
            messagebox.showerror("並べ替えできません", "作業セットメンバーの順番を保存できませんでした。", parent=self)
            return
        self.refresh_all()
        self.slot_tree.selection_set(f"item-{item.item_id}")
        self.status_var.set("作業セットメンバーの順番を更新しました。")

    def toggle_slot(self) -> None:
        project = self._selected_project()
        item = self._selected_item()
        if project is None or item is None:
            return
        try:
            self.service.update_item(
                project.project_id, item.item_id, enabled=not item.enabled
            )
        except (KeyError, ConfigError, ValueError):
            messagebox.showerror("保存できません", "Enabled状態を保存できませんでした。", parent=self)
            return
        self.refresh_all()

    def remove_slot(self) -> None:
        project = self._selected_project()
        item = self._selected_item()
        if project is None or item is None:
            return
        if not messagebox.askyesno(
            "フォルダを削除",
            "登録情報だけを削除し、実フォルダは削除しません。続けますか？",
            parent=self,
        ):
            return
        try:
            self.service.remove_item(project.project_id, item.item_id)
        except (KeyError, ConfigError, ValueError):
            messagebox.showerror("削除できません", "作業セットメンバーを削除できませんでした。", parent=self)
            return
        self.refresh_all()

    # ----- non-blocking Explorer actions ----------------------------------

    def _run_async(self, task: Callable[[], OperationResult], label: str) -> None:
        if self._busy:
            self.status_var.set("前の操作が完了するまでお待ちください。")
            return
        self._busy = True
        self.status_var.set(f"{label}中…")

        def worker() -> None:
            try:
                self._result_queue.put(("result", task()))
            except ConfigError as exc:
                self._result_queue.put(("config_error", exc.reason_code))
            except Exception:
                self._result_queue.put(("error", "INTERNAL_ERROR"))

        threading.Thread(target=worker, name="workspace-operation", daemon=True).start()
        self.after(50, self._poll_result)

    def _poll_result(self) -> None:
        try:
            kind, value = self._result_queue.get_nowait()
        except queue.Empty:
            self.after(50, self._poll_result)
            return
        self._busy = False
        if kind == "result":
            self._show_operation_result(value)  # type: ignore[arg-type]
        else:
            self.status_var.set("操作に失敗しました（固定理由コード: %s）。" % value)
        self.refresh_all()

    def open_workspace(self) -> None:
        project = self._selected_project()
        if project is None:
            return
        self._run_async(lambda: self.service.open_workspace(project.project_id), "OPEN")

    def switch_project(self) -> None:
        index = self._selected_project_index()
        if index is None:
            return
        self._run_async(lambda: self.service.switch_project(index), "作業セット切替")

    def close_workspace(self) -> None:
        project = self._selected_project()
        if project is None:
            return
        self._run_async(lambda: self.service.close_workspace(project.project_id), "CLOSE")

    def remember_layout(self) -> None:
        project = self._selected_project()
        if project is None:
            return
        self._run_async(
            lambda: self.service.remember_layout(project.project_id),
            "配置記憶",
        )

    def reset_layout(self) -> None:
        project = self._selected_project()
        if project is None:
            return
        selected = self._selected_item()
        item_id = selected.item_id if selected is not None and selected.item_type == "FOLDER" else None
        if item_id is None and not messagebox.askyesno(
            "配置を解除",
            "この作業セットのFolder配置記憶をすべて解除しますか？登録Folderは削除しません。",
            parent=self,
        ):
            return
        self._run_async(
            lambda: self.service.reset_layout(project.project_id, item_id),
            "配置解除",
        )

    def _show_operation_result(self, result: OperationResult) -> None:
        reasons = ", ".join(result.reason_codes) if result.reason_codes else "なし"
        self.status_var.set(
            f"{result.action}: 成功 {result.success_count} / 失敗 {result.failure_count} / "
            f"safe-skip {result.safe_skip_count} / duplicate {result.duplicate_count}"
            f" / 配置記憶 {result.layout_saved_count} / 配置適用 {result.layout_apply_ok_count}"
            f" / 配置safe-skip {result.layout_safe_skip_count}"
            f" / ownership {result.ownership_confirmed_count}/{result.new_hwnd_count}"
            f"（理由: {reasons}）"
        )

    # ----- Trouble Recorder ----------------------------------------------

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
        if self._trouble_button is not None:
            self._trouble_button.configure(text="トラブル記録終了")
        if self._trouble_review_button is not None:
            self._trouble_review_button.configure(state="disabled")
        self.status_var.set("トラブル記録中… 通常操作を行い、終わったら同じボタンで終了してください。")
        self.after(250, self._trouble_tick)

    def stop_trouble_recording(self) -> None:
        if not self.service.trouble_recorder.running:
            return
        self.service.stop_trouble_recording()
        self._trouble_review_available = True
        if self._trouble_button is not None:
            self._trouble_button.configure(text="トラブル記録開始")
        if self._trouble_review_button is not None:
            self._trouble_review_button.configure(state="normal")
        self.status_var.set("トラブル記録を終了しました。『この記録を確認』で内容を確認できます。")
        self.show_trouble_preview()

    def _trouble_tick(self) -> None:
        if not self.service.trouble_recorder.running:
            return
        status = self.service.trouble_status()
        elapsed_seconds = int(status["elapsed_ms"]) // 1000
        self.status_var.set(
            "トラブル記録中… 経過 %d 秒 / events %d / dropped %d"
            % (
                elapsed_seconds,
                int(status["event_count"]),
                int(status["dropped_count"]),
            )
        )
        self.after(250, self._trouble_tick)

    def review_trouble_recording(self) -> None:
        if self._trouble_review_available:
            self.show_trouble_preview()

    def show_trouble_preview(self) -> None:
        dialog = tk.Toplevel(self)
        dialog.title("トラブル記録を確認")
        dialog.geometry("780x620")
        dialog.transient(self)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(0, weight=1)
        text = tk.Text(dialog, wrap="none", font=("Consolas", 10))
        text.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)
        buttons = ttk.Frame(dialog)
        buttons.grid(row=1, column=0, sticky="ew", padx=8, pady=(0, 8))

        privacy_label = ttk.Label(buttons)
        privacy_label.pack(side="left")

        def refresh_preview() -> None:
            passed, payload, _reasons = self.service.trouble_prepare_copy()
            text.configure(state="normal")
            text.delete("1.0", "end")
            text.insert("1.0", payload)
            text.configure(state="disabled")
            privacy_label.configure(
                text="Privacy self-check: PASS" if passed else "Privacy self-check: FAIL"
            )

        def copy() -> None:
            passed, payload, _reasons = self.service.trouble_prepare_copy()
            if not passed:
                self.status_var.set("コピー禁止: privacy self-check FAIL")
                return
            try:
                self.clipboard_clear()
                self.clipboard_append(payload)
                self.update()
            except tk.TclError:
                self.status_var.set("コピーに失敗しました。固定理由コード: CLIPBOARD_COPY_FAILED")
                return
            self.status_var.set("トラブル記録をクリップボードへコピーしました。")

        ttk.Button(buttons, text="この記録を確認", command=refresh_preview).pack(
            side="left", padx=8
        )
        ttk.Button(buttons, text="この記録をコピー", command=copy).pack(
            side="right", padx=4
        )
        ttk.Button(buttons, text="閉じる", command=dialog.destroy).pack(side="right")
        refresh_preview()

    def show_about(self) -> None:
        messagebox.showinfo(
            "About",
            f"{APP_NAME}\nVersion {APP_VERSION}\n"
            "登録フォルダ、作業セットOPEN/CLOSE/切替、手動Trouble Recorder",
            parent=self,
        )

    def _on_close(self) -> None:
        # Explicitly avoid touching any Explorer window on application exit.
        self.service.close_for_application_exit()
        self.destroy()


def main() -> None:
    try:
        app = FolderToolApp()
    except ConfigError:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "設定を読み込めません", "local configを読み込めませんでした。固定理由コードを確認してください。"
        )
        root.destroy()
        return
    app.mainloop()


if __name__ == "__main__":
    main()
