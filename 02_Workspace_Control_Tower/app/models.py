"""Serializable作業セット、メンバー、将来Recipeのモデル。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from functools import cmp_to_key
import re
from typing import Any
import unicodedata
import uuid

from .constants import (
    DEFAULT_ITEM_RISK,
    LAYOUT_STATES,
    MAX_ITEMS,
    MAX_SLOTS,
    RISK_CAUTION,
    RISK_NORMAL,
    is_item_type,
    is_role,
    is_risk_class,
)


def now_local_iso() -> str:
    """Return current local time in ISO 8601 with timezone offset to the second."""

    return datetime.now().astimezone().replace(microsecond=0).isoformat()


def new_project_id() -> str:
    """Create a local-only stable identifier for a registered作業セット。"""

    return uuid.uuid4().hex


def new_item_id() -> str:
    """Create a local-only stable identifier for a作業セット member."""

    return uuid.uuid4().hex


@dataclass
class WindowLayout:
    """Local-only saved geometry for one owned Explorer window.

    The monitor marker is an ordinal plus the captured work-area rectangle.
    It deliberately does not contain a device name, serial, MAC, or title.
    ``enabled=False`` is the backward-compatible default for old configs.
    """

    enabled: bool = False
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0
    state: str = "normal"
    monitor_index: int | None = None
    work_area: tuple[int, int, int, int] | None = None

    def validate(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("layout enabled must be boolean")
        for value in (self.x, self.y, self.width, self.height):
            if not isinstance(value, int) or isinstance(value, bool):
                raise ValueError("layout geometry must be integer")
        if self.state not in LAYOUT_STATES:
            raise ValueError("unknown layout state")
        if self.monitor_index is not None and (
            not isinstance(self.monitor_index, int)
            or isinstance(self.monitor_index, bool)
            or self.monitor_index < 0
        ):
            raise ValueError("layout monitor index must be non-negative")
        if self.work_area is not None:
            if len(self.work_area) != 4 or any(
                not isinstance(value, int) or isinstance(value, bool)
                for value in self.work_area
            ):
                raise ValueError("layout work area must contain four integers")

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        return {
            "enabled": self.enabled,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "state": self.state,
            "monitor_index": self.monitor_index,
            "work_area": None if self.work_area is None else list(self.work_area),
        }

    @classmethod
    def from_dict(cls, raw: object) -> "WindowLayout | None":
        """Load a layout without making an old config unreadable.

        A missing or malformed optional layout is treated as disabled.  The
        service still performs a second geometry validation before applying a
        layout, so an invalid size can never be sent to a window API.
        """

        if raw is None:
            return None
        if not isinstance(raw, dict):
            return None
        try:
            raw_work_area = raw.get("work_area")
            work_area: tuple[int, int, int, int] | None
            if raw_work_area is None:
                work_area = None
            elif isinstance(raw_work_area, (list, tuple)) and len(raw_work_area) == 4:
                work_area = tuple(int(value) for value in raw_work_area)  # type: ignore[assignment]
            else:
                return None
            layout = cls(
                enabled=bool(raw.get("enabled", False)),
                x=int(raw.get("x", 0)),
                y=int(raw.get("y", 0)),
                width=int(raw.get("width", 0)),
                height=int(raw.get("height", 0)),
                state=str(raw.get("state", "normal")),
                monitor_index=(
                    None
                    if raw.get("monitor_index") is None
                    else int(raw.get("monitor_index"))
                ),
                work_area=work_area,
            )
            layout.validate()
            return layout
        except (TypeError, ValueError, OverflowError):
            return None


# A descriptive alias keeps the model readable for Folder-focused callers.
FolderLayout = WindowLayout

_COLOR_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def validate_display_color(value: Any) -> str | None:
    """Validate and normalize display_color as #RRGGBB, or return None on invalid."""
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    val = value.strip()
    if not val:
        return None
    if _COLOR_HEX_RE.match(val):
        return val.upper()
    return None


@dataclass
class WorkspaceItem:
    """One extensible作業セット member.

    ``target`` is a local folder path, file path, application path, URL, or a
    future recipe identifier depending on ``item_type``. No item executor is
    implied by this data model; execution policy remains in the service layer.
    """

    item_id: str
    item_type: str
    display_name: str
    target: str = ""
    enabled: bool = True
    order: int = 0
    risk_class: str = RISK_NORMAL
    role: str = "OTHER"
    metadata: dict[str, Any] = field(default_factory=dict)
    layout: WindowLayout | None = None
    display_color: str | None = None

    def validate(self) -> None:
        if not self.item_id or not isinstance(self.item_id, str):
            raise ValueError("item id is required")
        if not is_item_type(self.item_type):
            raise ValueError("unknown item type")
        if not isinstance(self.display_name, str):
            raise ValueError("item display name must be a string")
        if not isinstance(self.target, str):
            raise ValueError("item target must be a string")
        if not isinstance(self.enabled, bool):
            raise ValueError("item enabled must be boolean")
        if int(self.order) < 0:
            raise ValueError("item order must be non-negative")
        if not is_risk_class(self.risk_class):
            raise ValueError("unknown risk class")
        if not is_role(self.role):
            raise ValueError("unknown item role")
        if not isinstance(self.metadata, dict):
            raise ValueError("item metadata must be a dictionary")
        if self.display_color is not None and not isinstance(self.display_color, str):
            raise ValueError("item display_color must be a string or None")
        self.display_color = validate_display_color(self.display_color)
        if self.layout is not None:
            self.layout.validate()

    @property
    def effective_display_name(self) -> str:
        """Return a safe display label when an old/blank name is loaded."""

        return self.display_name.strip() or f"{self.item_type} {self.order + 1}"

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        return {
            "item_id": self.item_id,
            "item_type": self.item_type,
            "display_name": self.display_name,
            "target": self.target,
            "enabled": self.enabled,
            "order": int(self.order),
            "risk_class": self.risk_class,
            "role": self.role,
            "metadata": dict(self.metadata),
            "layout": None if self.layout is None else self.layout.to_dict(),
            "display_color": self.display_color,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "WorkspaceItem":
        metadata = raw.get("metadata", {})
        if not isinstance(metadata, dict):
            raise ValueError("item metadata must be a dictionary")
        item_type = str(raw["item_type"])
        item = cls(
            item_id=str(raw["item_id"]),
            item_type=item_type,
            display_name=str(raw.get("display_name", "")),
            target=str(raw.get("target", "")),
            enabled=bool(raw.get("enabled", True)),
            order=int(raw.get("order", 0)),
            risk_class=str(raw.get("risk_class", DEFAULT_ITEM_RISK.get(item_type, RISK_CAUTION))),
            role=str(raw.get("role", "OTHER")),
            metadata=dict(metadata),
            layout=WindowLayout.from_dict(raw.get("layout")),
            display_color=validate_display_color(raw.get("display_color")),
        )
        item.validate()
        return item


@dataclass
class FolderSlot:
    """V0.1-compatible view of one FOLDER WorkspaceItem."""

    slot_number: int
    role: str = "OTHER"
    path: str = ""
    enabled: bool = True
    display_name: str = ""
    item_id: str = ""
    layout: WindowLayout | None = None
    display_color: str | None = None

    def validate(self) -> None:
        if not 1 <= int(self.slot_number) <= MAX_SLOTS:
            raise ValueError("slot number out of range")
        if not is_role(self.role):
            raise ValueError("unknown folder role")
        if not isinstance(self.path, str):
            raise ValueError("folder path must be a string")
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled must be boolean")
        if not isinstance(self.display_name, str):
            raise ValueError("folder display name must be a string")
        if not isinstance(self.item_id, str):
            raise ValueError("folder item id must be a string")
        if self.display_color is not None and not isinstance(self.display_color, str):
            raise ValueError("folder display_color must be a string or None")
        self.display_color = validate_display_color(self.display_color)
        if self.layout is not None:
            self.layout.validate()

    @property
    def effective_display_name(self) -> str:
        """Return a useful local label while preserving blank legacy values."""

        return self.display_name.strip() or f"Folder {self.slot_number}"

    def to_item(self, order: int | None = None) -> WorkspaceItem:
        """Convert the compatibility view into the extensible item model."""

        item_id = self.item_id or f"folder-slot-{self.slot_number}"
        return WorkspaceItem(
            item_id=item_id,
            item_type="FOLDER",
            display_name=self.display_name,
            target=self.path,
            enabled=self.enabled,
            order=self.slot_number - 1 if order is None else int(order),
            risk_class=RISK_NORMAL,
            role=self.role,
            layout=self.layout,
            display_color=self.display_color,
        )

    @classmethod
    def from_item(cls, item: WorkspaceItem, slot_number: int) -> "FolderSlot":
        if item.item_type != "FOLDER":
            raise ValueError("only FOLDER items can become FolderSlot")
        return cls(
            slot_number=int(slot_number),
            role=item.role,
            path=item.target,
            enabled=item.enabled,
            display_name=item.display_name,
            item_id=item.item_id,
            layout=item.layout,
            display_color=item.display_color,
        )

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        payload = {
            "slot_number": int(self.slot_number),
            "role": self.role,
            "path": self.path,
            "enabled": self.enabled,
            "display_name": self.display_name,
            "item_id": self.item_id,
            "display_color": self.display_color,
        }
        if self.layout is not None:
            payload["layout"] = self.layout.to_dict()
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "FolderSlot":
        slot_number = int(raw["slot_number"])
        slot = cls(
            slot_number=slot_number,
            role=str(raw.get("role", "OTHER")),
            path=str(raw.get("path", "")),
            enabled=bool(raw.get("enabled", True)),
            display_name=str(raw.get("display_name", "")),
            item_id=str(raw.get("item_id") or f"folder-slot-{slot_number}"),
            layout=WindowLayout.from_dict(raw.get("layout")),
            display_color=validate_display_color(raw.get("display_color")),
        )
        slot.validate()
        return slot


@dataclass
class AutomationStep:
    """Future recipe step; execution is intentionally not implemented yet."""

    action: str
    target_item_id: str | None = None
    risk_class: str = RISK_CAUTION
    requires_human_confirmation: bool = True
    parameters: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        if not self.action.strip():
            raise ValueError("recipe action is required")
        if self.target_item_id is not None and not isinstance(self.target_item_id, str):
            raise ValueError("recipe target item id must be a string or null")
        if not is_risk_class(self.risk_class):
            raise ValueError("unknown recipe risk class")
        if not isinstance(self.requires_human_confirmation, bool):
            raise ValueError("recipe confirmation flag must be boolean")
        if not isinstance(self.parameters, dict):
            raise ValueError("recipe parameters must be a dictionary")

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        return {
            "action": self.action,
            "target_item_id": self.target_item_id,
            "risk_class": self.risk_class,
            "requires_human_confirmation": self.requires_human_confirmation,
            "parameters": dict(self.parameters),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AutomationStep":
        parameters = raw.get("parameters", {})
        if not isinstance(parameters, dict):
            raise ValueError("recipe parameters must be a dictionary")
        step = cls(
            action=str(raw["action"]),
            target_item_id=(None if raw.get("target_item_id") is None else str(raw["target_item_id"])),
            risk_class=str(raw.get("risk_class", RISK_CAUTION)),
            requires_human_confirmation=bool(raw.get("requires_human_confirmation", True)),
            parameters=dict(parameters),
        )
        step.validate()
        return step


@dataclass
class AutomationRecipe:
    """Persisted future automation plan; it has no executor in this stage."""

    recipe_id: str
    display_name: str
    steps: list[AutomationStep] = field(default_factory=list)
    enabled: bool = False
    risk_class: str = RISK_CAUTION

    def validate(self) -> None:
        if not self.recipe_id or not isinstance(self.recipe_id, str):
            raise ValueError("recipe id is required")
        if not self.display_name.strip():
            raise ValueError("recipe display name is required")
        if not isinstance(self.enabled, bool):
            raise ValueError("recipe enabled must be boolean")
        if not is_risk_class(self.risk_class):
            raise ValueError("unknown recipe risk class")
        if len(self.steps) > MAX_ITEMS:
            raise ValueError("too many recipe steps")
        for step in self.steps:
            step.validate()

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        return {
            "recipe_id": self.recipe_id,
            "display_name": self.display_name,
            "steps": [step.to_dict() for step in self.steps],
            "enabled": self.enabled,
            "risk_class": self.risk_class,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AutomationRecipe":
        recipe = cls(
            recipe_id=str(raw["recipe_id"]),
            display_name=str(raw["display_name"]),
            steps=[AutomationStep.from_dict(value) for value in raw.get("steps", [])],
            enabled=bool(raw.get("enabled", False)),
            risk_class=str(raw.get("risk_class", RISK_CAUTION)),
        )
        recipe.validate()
        return recipe


@dataclass
class Project:
    """A registered作業セット with extensible members and legacy folder views."""

    project_id: str
    display_name: str
    order: int
    created_at_local: str | None = None
    last_used_at_local: str | None = None
    display_color: str | None = None
    slots: list[FolderSlot] = field(default_factory=list)
    items: list[WorkspaceItem] = field(default_factory=list)

    def _ensure_item_model(self) -> None:
        """Keep V0.1 ``slots`` and the extensible item model compatible."""

        if self.items and not self.slots:
            self.slots = [
                FolderSlot.from_item(item, index + 1)
                for index, item in enumerate(
                    sorted(
                        (item for item in self.items if item.item_type == "FOLDER"),
                        key=lambda item: (item.order, item.item_id),
                    )
                )
            ]
        self.sync_items_from_slots()

    def sync_items_from_slots(self) -> None:
        """Refresh FOLDER items from the V0.1 compatibility list."""

        existing_folders = {
            item.item_id: item for item in self.items if item.item_type == "FOLDER"
        }
        nonfolders = [item for item in self.items if item.item_type != "FOLDER"]
        folder_items: list[WorkspaceItem] = []
        for index, slot in enumerate(sorted(self.slots, key=lambda item: item.slot_number)):
            if not slot.item_id:
                slot.item_id = f"folder-slot-{slot.slot_number}"
            item = existing_folders.get(slot.item_id) or slot.to_item(index)
            item.item_type = "FOLDER"
            item.display_name = slot.display_name
            item.target = slot.path
            item.enabled = slot.enabled
            item.order = index
            item.risk_class = RISK_NORMAL
            item.role = slot.role
            if slot.layout is not None:
                item.layout = slot.layout
            elif item.layout is not None:
                slot.layout = item.layout
            if slot.display_color is not None:
                item.display_color = slot.display_color
            elif item.display_color is not None:
                slot.display_color = item.display_color
            folder_items.append(item)
        for index, item in enumerate(
            sorted(nonfolders, key=lambda value: (value.order, value.item_id)),
            start=len(folder_items),
        ):
            item.order = index
        self.items = folder_items + nonfolders

    def validate(self) -> None:
        self._ensure_item_model()
        if not self.project_id or not isinstance(self.project_id, str):
            raise ValueError("project id is required")
        if not isinstance(self.display_name, str):
            raise ValueError("project display name must be a string")
        if int(self.order) < 0:
            raise ValueError("project order must be non-negative")
        if self.created_at_local is not None and not isinstance(self.created_at_local, str):
            raise ValueError("project created_at_local must be a string or None")
        if self.last_used_at_local is not None and not isinstance(self.last_used_at_local, str):
            raise ValueError("project last_used_at_local must be a string or None")
        if self.display_color is not None and not isinstance(self.display_color, str):
            raise ValueError("project display_color must be a string or None")
        self.display_color = validate_display_color(self.display_color)
        if len(self.slots) > MAX_SLOTS:
            raise ValueError("too many folder slots")
        if len(self.items) > MAX_ITEMS:
            raise ValueError("too many workspace items")
        numbers: set[int] = set()
        for slot in self.slots:
            slot.validate()
            if slot.slot_number in numbers:
                raise ValueError("duplicate slot number")
            numbers.add(slot.slot_number)
        item_ids: set[str] = set()
        orders: set[int] = set()
        for item in self.items:
            item.validate()
            if item.item_id in item_ids:
                raise ValueError("duplicate workspace item id")
            item_ids.add(item.item_id)
            if item.order in orders:
                raise ValueError("duplicate workspace item order")
            orders.add(item.order)

    def sorted_slots(self) -> list[FolderSlot]:
        self._ensure_item_model()
        return sorted(self.slots, key=lambda item: item.slot_number)

    def sorted_items(self) -> list[WorkspaceItem]:
        self._ensure_item_model()
        return sorted(self.items, key=lambda item: (item.order, item.item_id))

    def find_item(self, item_id: str) -> WorkspaceItem:
        self._ensure_item_model()
        for item in self.items:
            if item.item_id == item_id:
                return item
        raise KeyError("workspace item not found")

    def to_dict(self) -> dict[str, Any]:
        self._ensure_item_model()
        self.validate()
        return {
            "project_id": self.project_id,
            "display_name": self.display_name,
            "order": int(self.order),
            "created_at_local": self.created_at_local,
            "last_used_at_local": self.last_used_at_local,
            "display_color": self.display_color,
            "slots": [slot.to_dict() for slot in self.sorted_slots()],
            "items": [item.to_dict() for item in self.sorted_items()],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Project":
        raw_items = raw.get("items", [])
        if not isinstance(raw_items, list):
            raise ValueError("workspace items must be a list")
        raw_slots = raw.get("slots", [])
        if not isinstance(raw_slots, list):
            raise ValueError("folder slots must be a list")
        raw_created_at = raw.get("created_at_local")
        if raw_created_at is None:
            raw_created_at = raw.get("created_at")
        raw_last_used = raw.get("last_used_at_local")
        if raw_last_used is None:
            raw_last_used = raw.get("last_used_at")
        project = cls(
            project_id=str(raw["project_id"]),
            display_name=str(raw["display_name"]),
            order=int(raw.get("order", 0)),
            created_at_local=str(raw_created_at) if raw_created_at is not None else None,
            last_used_at_local=str(raw_last_used) if raw_last_used is not None else None,
            display_color=validate_display_color(raw.get("display_color")),
            slots=[FolderSlot.from_dict(value) for value in raw_slots],
            items=[WorkspaceItem.from_dict(value) for value in raw_items],
        )
        project.validate()
        return project


def katakana_to_hiragana(text: str) -> str:
    """Map full-width Katakana characters (U+30A1..U+30F6) to Hiragana."""
    return "".join(
        chr(ord(c) - 0x60) if 0x30A1 <= ord(c) <= 0x30F6 else c
        for c in text
    )


def normalize_name_for_sort(text: str) -> list[Any]:
    """Normalize project display name for Japanese/natural sorting.

    1. NFKC normalization (full-width ASCII -> half-width, half-width Kana -> full-width Kana).
    2. Katakana -> Hiragana to group phonetic homophones together.
    3. casefold to ignore ASCII/Unicode case differences.
    4. natural sort tokenization (digits as integers, others as strings).
    """
    nfkc = unicodedata.normalize("NFKC", text)
    kana_normalized = katakana_to_hiragana(nfkc)
    folded = kana_normalized.casefold()
    tokens: list[Any] = []
    for part in re.split(r"(\d+)", folded):
        if not part:
            continue
        if part.isdigit():
            tokens.append(int(part))
        else:
            tokens.append(part)
    return tokens


def project_name_sort_key(project: Project) -> tuple[Any, ...]:
    """Sort key for projects:

    1. Blank / empty display_name placed at the end (empty_flag = 1, non-empty = 0).
    2. Normalized name tokens (natural sort, case-insensitive, Katakana~Hiragana equivalent).
    3. Tie-breakers: created_at_local, order, project_id.
    """
    name = (project.display_name or "").strip()
    empty_flag = 1 if not name else 0
    tokens = normalize_name_for_sort(name) if name else []
    return (
        empty_flag,
        tokens,
        project.created_at_local or "",
        project.order,
        project.project_id,
    )


def compare_projects_by_name(a: Project, b: Project) -> int:
    """Compare two projects by display_name order with stable tie-break."""
    key_a = project_name_sort_key(a)
    key_b = project_name_sort_key(b)
    if key_a < key_b:
        return -1
    elif key_a > key_b:
        return 1
    return 0


def compare_projects_mru(a: Project, b: Project) -> int:
    """Compare two projects for MRU order.

    1. Projects with last_used_at_local are sorted newest first.
    2. Projects without last_used_at_local are sorted after used projects.
    3. Unused projects preserve order ascending (registration order).
       Ties in timestamps or orders break by order then project_id.
    """

    if a.last_used_at_local and b.last_used_at_local:
        if a.last_used_at_local != b.last_used_at_local:
            return -1 if a.last_used_at_local > b.last_used_at_local else 1
        return 0
    elif a.last_used_at_local:
        return -1
    elif b.last_used_at_local:
        return 1
    elif a.created_at_local and b.created_at_local and a.order == b.order:
        if a.created_at_local != b.created_at_local:
            return -1 if a.created_at_local > b.created_at_local else 1

    if a.order != b.order:
        return -1 if a.order < b.order else 1
    if a.project_id != b.project_id:
        return -1 if a.project_id < b.project_id else 1
    return 0


@dataclass
class WorkspaceConfig:
    """Local configuration; it contains registration metadata only."""

    projects: list[Project] = field(default_factory=list)
    active_project_id: str | None = None
    recipes: list[AutomationRecipe] = field(default_factory=list)

    def validate(self) -> None:
        ids: set[str] = set()
        for project in self.projects:
            project.validate()
            if project.project_id in ids:
                raise ValueError("duplicate project id")
            ids.add(project.project_id)
        if self.active_project_id is not None and self.active_project_id not in ids:
            raise ValueError("active project id is not registered")
        recipe_ids: set[str] = set()
        for recipe in self.recipes:
            recipe.validate()
            if recipe.recipe_id in recipe_ids:
                raise ValueError("duplicate recipe id")
            recipe_ids.add(recipe.recipe_id)

    def normalize_order(self) -> None:
        self.projects.sort(key=project_name_sort_key)
        for index, project in enumerate(self.projects):
            project.order = index

    def to_dict(self, schema_version: int) -> dict[str, Any]:
        self.validate()
        self.normalize_order()
        return {
            "schema_version": int(schema_version),
            "active_project_id": self.active_project_id,
            "projects": [project.to_dict() for project in self.projects],
            "recipes": [recipe.to_dict() for recipe in self.recipes],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "WorkspaceConfig":
        raw_recipes = raw.get("recipes", [])
        if not isinstance(raw_recipes, list):
            raise ValueError("recipes must be a list")
        config = cls(
            projects=[Project.from_dict(value) for value in raw.get("projects", [])],
            active_project_id=raw.get("active_project_id"),
            recipes=[AutomationRecipe.from_dict(value) for value in raw_recipes],
        )
        config.validate()
        config.normalize_order()
        return config
