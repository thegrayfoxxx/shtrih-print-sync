"""Настройки источника, профилей и весов внутри главного окна."""

from collections.abc import Callable
from uuid import uuid4

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ...application.settings_service import SettingsService
from ...infrastructure.jobs import describe_error
from ..widgets.icons import icon_button
from .forms import FormTools


class ScaleGroups(FormTools):
    def __init__(
        self,
        *,
        service: SettingsService,
        persist: Callable[..., None],
        saved: Callable[[str], None],
        confirm_removal: Callable[[str], bool],
        set_error: Callable[[QLabel, str], None],
        dialog_parent: QWidget,
    ) -> None:
        self._editing_scale_group: str | None = None
        self.service = service
        self.persist = persist
        self.saved = saved
        self.confirm_removal = confirm_removal
        self.set_error = set_error
        self.dialog_parent = dialog_parent

    def _build_scale_groups_dialog(self) -> None:
        dialog = QDialog(self.dialog_parent)
        dialog.setObjectName("scaleGroupsDialog")
        dialog.setWindowTitle("Группы весов")
        dialog.resize(520, 430)
        layout = QVBoxLayout(dialog)

        hint = QLabel(
            "Именованные группы помогают выбрать несколько весов. Отключённые "
            "весы остаются в группе: после включения их состав не изменится."
        )
        hint.setObjectName("subtitle")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        row = QHBoxLayout()
        self._scale_group_list = QListWidget()
        self._scale_group_list.setAccessibleName("Группы весов")
        self._scale_group_list.setObjectName("scaleGroupList")
        self._scale_group_list.setMinimumWidth(190)
        self._scale_group_list.setMinimumHeight(110)
        self._scale_group_list.itemSelectionChanged.connect(
            self._load_selected_scale_group
        )
        row.addWidget(self._scale_group_list, 1)

        list_actions = QVBoxLayout()
        self._scale_group_new = icon_button("Новая группа", "add", "secondaryButton")
        self._scale_group_new.setObjectName("scaleGroupNewButton")
        self._scale_group_new.clicked.connect(self._new_scale_group)
        list_actions.addWidget(self._scale_group_new)
        self._scale_group_delete = icon_button(
            "Удалить группу", "remove", "dangerButton"
        )
        self._scale_group_delete.setObjectName("scaleGroupDeleteButton")
        self._scale_group_delete.clicked.connect(self._delete_scale_group)
        list_actions.addWidget(self._scale_group_delete)
        list_actions.addStretch(1)
        row.addLayout(list_actions)
        layout.addLayout(row, 1)

        form = self._form()
        self._scale_group_name = QLineEdit()
        self._scale_group_name.setObjectName("scaleGroupName")
        self._scale_group_name.setPlaceholderText("Например, «Прилавок»")
        self._scale_group_name.textChanged.connect(
            lambda _text: self.set_error(self._scale_group_error, "")
        )
        form.addRow("Название группы", self._scale_group_name)
        layout.addLayout(form)

        members = QLabel("Весы в группе")
        layout.addWidget(members)
        self._scale_group_members = QWidget()
        self._scale_group_members.setObjectName("scaleGroupMembers")
        self._scale_group_members_layout = QVBoxLayout(self._scale_group_members)
        self._scale_group_members_layout.setContentsMargins(0, 0, 0, 0)
        self._scale_group_member_boxes: dict[str, QCheckBox] = {}
        member_scroll = QScrollArea()
        member_scroll.setWidgetResizable(True)
        member_scroll.setFrameShape(QFrame.Shape.NoFrame)
        member_scroll.setWidget(self._scale_group_members)
        member_scroll.setMinimumHeight(100)
        layout.addWidget(member_scroll, 1)

        self._scale_group_error = self._error_label()
        layout.addWidget(self._scale_group_error)

        buttons = QHBoxLayout()
        self._scale_group_save = icon_button(
            "Сохранить группу", "save", "primaryButton"
        )
        self._scale_group_save.setObjectName("scaleGroupSaveButton")
        self._scale_group_save.clicked.connect(self._save_scale_group)
        buttons.addWidget(self._scale_group_save)
        buttons.addStretch(1)
        close = icon_button("Закрыть", "back")
        close.setObjectName("scaleGroupsCloseButton")
        close.clicked.connect(dialog.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)

        self._scale_groups_dialog = dialog

    def _open_scale_groups(self) -> None:
        if not self._scale_groups_dialog.isHidden():
            self._scale_groups_dialog.raise_()
            self._scale_group_name.setFocus()
            return
        self.set_error(self._scale_group_error, "")
        selected = self._selected_key(self._scale_group_list)
        self._refresh_scale_groups(selected)
        if self.service.scale_groups:
            if self._selected_key(self._scale_group_list) is None:
                self._select_key(
                    self._scale_group_list, next(iter(self.service.scale_groups))
                )
        else:
            self._new_scale_group()
        self._scale_groups_dialog.open()

    def _refresh_scale_groups(self, preferred: str | None = None) -> None:
        current = (
            preferred
            if preferred is not None
            else self._selected_key(self._scale_group_list)
        )
        self._scale_group_list.clear()
        for key, entry in self.service.scale_groups.items():
            group = entry if isinstance(entry, dict) else {}
            item = QListWidgetItem(str(group.get("name", key)))
            item.setData(Qt.ItemDataRole.UserRole, key)
            self._scale_group_list.addItem(item)
        if current is not None and any(
            self._scale_group_list.item(row).data(Qt.ItemDataRole.UserRole) == current
            for row in range(self._scale_group_list.count())
        ):
            self._select_key(self._scale_group_list, current)

    def _load_selected_scale_group(self) -> None:
        key = self._selected_key(self._scale_group_list)
        if key is None:
            return
        entry = self.service.scale_groups.get(key)
        group = entry if isinstance(entry, dict) else {}
        members = group.get("members", [])
        selected = (
            {member for member in members if isinstance(member, str)}
            if isinstance(members, list)
            else set()
        )
        self._editing_scale_group = key
        self._scale_group_name.setText(str(group.get("name", "")))
        self._refresh_scale_group_members(selected)
        self.set_error(self._scale_group_error, "")

    def _new_scale_group(self) -> None:
        self._scale_group_list.setCurrentRow(-1)
        self._scale_group_list.clearSelection()
        self._editing_scale_group = None
        name = "Новая группа"
        suffix = 2
        used = {
            str(entry.get("name", "")).strip().casefold()
            for entry in self.service.scale_groups.values()
            if isinstance(entry, dict)
        }
        while name.casefold() in used:
            name = f"Новая группа {suffix}"
            suffix += 1
        self._scale_group_name.setText(name)
        self._refresh_scale_group_members(set())
        self.set_error(self._scale_group_error, "")
        self._scale_group_name.setFocus()
        self._scale_group_name.selectAll()

    def _refresh_scale_group_members(self, selected: set[str]) -> None:
        while (item := self._scale_group_members_layout.takeAt(0)) is not None:
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._scale_group_member_boxes = {}
        if not self.service.scales:
            hint = QLabel("Сначала добавьте весы на вкладке «Весы».")
            hint.setObjectName("subtitle")
            hint.setWordWrap(True)
            self._scale_group_members_layout.addWidget(hint)
        for key, entry in self.service.scales.items():
            scale = entry if isinstance(entry, dict) else {}
            name = str(scale.get("name", key))
            state = " (отключены)" if not scale.get("enabled", True) else ""
            box = QCheckBox(f"{name}{state}")
            box.setObjectName(f"scaleGroupMember_{key}")
            box.setChecked(key in selected)
            box.toggled.connect(
                lambda _checked: self.set_error(self._scale_group_error, "")
            )
            self._scale_group_member_boxes[key] = box
            self._scale_group_members_layout.addWidget(box)
        self._scale_group_members_layout.addStretch(1)

    def _save_scale_group(self) -> None:
        name = self._scale_group_name.text().strip()
        key = self._editing_scale_group
        members = [
            scale_key
            for scale_key, box in self._scale_group_member_boxes.items()
            if box.isChecked()
        ]
        try:
            if not name:
                raise ValueError("Введите название группы весов.")
            group_key = key or f"scale_group_{uuid4().hex}"
            self.persist(
                scale_groups={
                    **self.service.scale_groups,
                    group_key: {"name": name, "members": members},
                }
            )
        except (OSError, ValueError) as error:
            self.set_error(self._scale_group_error, describe_error(error))
            return
        self._editing_scale_group = group_key
        self.set_error(self._scale_group_error, "")
        self._refresh_scale_groups(group_key)
        self.saved("Группа весов сохранена.")

    def _delete_scale_group(self) -> None:
        key = self._selected_key(self._scale_group_list)
        if key is None:
            return
        if not self.confirm_removal(
            "Удалить выбранную группу весов? Сами весы останутся в программе."
        ):
            return
        try:
            self.persist(
                scale_groups={
                    name: group
                    for name, group in self.service.scale_groups.items()
                    if name != key
                }
            )
        except (OSError, ValueError) as error:
            self.set_error(self._scale_group_error, describe_error(error))
            return
        if self._editing_scale_group == key:
            self._editing_scale_group = None
        self.set_error(self._scale_group_error, "")
        remaining = next(iter(self.service.scale_groups), None)
        self._refresh_scale_groups(remaining)
        if remaining is None:
            self._new_scale_group()
        self.saved("Группа весов удалена. Весы остались в программе.")
