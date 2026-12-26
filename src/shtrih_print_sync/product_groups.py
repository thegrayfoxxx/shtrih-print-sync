"""Выбор групп справочника в мастере ассортимента."""

from collections.abc import Mapping

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QGroupBox,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
)

from .icons import icon_button


class ProductGroupFields(QGroupBox):
    load_requested = Signal()
    changed = Signal()

    def __init__(self) -> None:
        super().__init__("Группы номенклатуры")
        self._available = False
        self._selected: set[str] = set()
        self._choices: list[tuple[str, str]] | None = None

        layout = QVBoxLayout(self)
        self.limit = QCheckBox("Брать товары только из выбранных групп")
        self.limit.toggled.connect(self._selection_changed)
        layout.addWidget(self.limit)
        self.include_subgroups = QCheckBox("Включать вложенные группы")
        self.include_subgroups.toggled.connect(self._selection_changed)
        layout.addWidget(self.include_subgroups)
        self.load_button = icon_button("Загрузить группы из 1С", "export")
        self.load_button.clicked.connect(self.load_requested.emit)
        layout.addWidget(self.load_button)
        self.groups = QListWidget()
        self.groups.setAccessibleName("Группы номенклатуры 1С")
        self.groups.setFixedHeight(150)
        self.groups.itemChanged.connect(self._group_checked)
        layout.addWidget(self.groups)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setObjectName("subtitle")
        layout.addWidget(self.hint)
        self.hide()

    def load(self, profile: Mapping[str, object]) -> None:
        keys = profile.get("product_groups")
        self._selected = (
            {key for key in keys if isinstance(key, str)}
            if isinstance(keys, list)
            else set()
        )
        self._choices = None
        with QSignalBlocker(self.limit), QSignalBlocker(self.include_subgroups):
            self.limit.setChecked(bool(self._selected))
            self.include_subgroups.setChecked(profile.get("include_subgroups") is True)
        self._render()
        self._update_controls()

    def set_hierarchy_available(self, available: bool) -> None:
        self._available = available
        self._update_controls()

    def show_groups(self, groups: list[tuple[str, str]]) -> None:
        self._choices = groups
        self._render()
        self._update_controls()

    def selection(self) -> tuple[tuple[str, ...], bool]:
        if not self.limit.isChecked():
            return (), False
        if not self._available:
            raise ValueError("Публикация 1С не содержит иерархию этого справочника.")
        if not self._selected:
            raise ValueError("Выберите группы товаров или отключите отбор по группам.")
        if self._choices is not None and self._selected.difference(
            key for key, _title in self._choices
        ):
            raise ValueError(
                "Снимите отметки с групп, которых больше нет в справочнике."
            )
        return tuple(sorted(self._selected)), self.include_subgroups.isChecked()

    def state(self) -> tuple[bool, frozenset[str], bool]:
        return (
            self.limit.isChecked(),
            frozenset(self._selected),
            self.include_subgroups.isChecked(),
        )

    def _render(self) -> None:
        choices = self._choices or []
        missing = self._selected.difference(key for key, _title in choices)
        with QSignalBlocker(self.groups):
            self.groups.clear()
            for key, title in choices:
                self._add_group(key, title)
            if self._choices is not None:
                for key in sorted(missing):
                    self._add_group(key, "Группа не найдена в публикации")

    def _add_group(self, key: str, title: str) -> None:
        item = QListWidgetItem(title)
        item.setData(Qt.ItemDataRole.UserRole, key)
        item.setFlags(
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsUserCheckable
        )
        item.setCheckState(
            Qt.CheckState.Checked if key in self._selected else Qt.CheckState.Unchecked
        )
        item.setToolTip(key)
        self.groups.addItem(item)

    def _group_checked(self, item: QListWidgetItem) -> None:
        key = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(key, str):
            return
        if item.checkState() == Qt.CheckState.Checked:
            self._selected.add(key)
        else:
            self._selected.discard(key)
        self._selection_changed()

    def _selection_changed(self) -> None:
        self._update_controls()
        self.changed.emit()

    def _update_controls(self) -> None:
        limited = self.limit.isChecked()
        self.setVisible(self._available or limited)
        self.include_subgroups.setVisible(limited and self._available)
        self.load_button.setVisible(limited and self._available)
        self.groups.setVisible(limited and self._available)
        self.hint.setVisible(limited)
        if not self._available:
            self.hint.setText(
                "В публикации нет полей иерархии. Проверьте настройку 1С."
            )
        elif self._choices is None:
            self.hint.setText(
                "Загрузите группы. Выбранные ранее группы будут отмечены."
            )
        else:
            self.hint.setText(f"Выбрано групп: {len(self._selected)}.")
