"""Настройки источника, профилей и весов внутри главного окна."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...application.settings_service import SettingsService
from ...infrastructure.jobs import SecretReader
from ..widgets.icons import icon_button
from ..widgets.operator import ActionRow
from .settings_map import ScaleMapCheckStatus


@dataclass(frozen=True, slots=True)
class PanelContext:
    """Общие данные и действия редакторов источников, ассортимента и весов."""

    service: SettingsService
    persist: Callable[..., None]
    saved: Callable[[str], None]
    confirm_removal: Callable[[str], bool]
    set_error: Callable[[QLabel, str], None]
    update_actions_enabled: Callable[[], None]
    mark_form_edited: Callable[[str], None]
    form_open: Callable[[], bool]
    snapshot_secrets: Callable[[], SecretReader]
    start_read: Callable[..., None]
    record_check: Callable[..., None]
    update_setup_route: Callable[[], None]
    profile_title: Callable[[str], str]
    edited_forms: set[str]
    status: QLabel
    dialog_parent: QStackedWidget


class SettingsActions(ActionRow):
    """Ряд внутри прокручиваемой вкладки сохраняет высоту всех кнопок."""

    def reflow(self):
        super().reflow()
        self.setMinimumHeight(self.controls.minimumSize().height())

    def event(self, event):
        result = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest and self.isVisible():
            self.reflow()
        return result


class FormTools:
    """Общие элементы форм и операции со списками без состояния страницы."""

    @staticmethod
    def _actions(layout: QVBoxLayout) -> QHBoxLayout:
        row = SettingsActions()
        # Ширину определяет область прокрутки, кнопки переносятся при сужении.
        row.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(row)
        return row.controls

    @staticmethod
    def _describe_combo(combo: QComboBox, caption: str) -> None:
        # Qt может отдавать текущее значение вместо имени списка.
        combo.setAccessibleName(caption)
        combo.setAccessibleDescription(f"{caption}. {combo.toolTip()}".strip())

    @staticmethod
    def _panel(title: str) -> tuple[QFrame, QVBoxLayout]:
        panel = QFrame()
        panel.setObjectName("panel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)
        heading = QLabel(title)
        font = heading.font()
        font.setBold(True)
        heading.setFont(font)
        layout.addWidget(heading)
        return panel, layout

    @staticmethod
    def _scale_group(title: str) -> tuple[QWidget, QVBoxLayout]:
        group = QWidget()
        layout = QVBoxLayout(group)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        heading = QLabel(title)
        font = heading.font()
        font.setBold(True)
        heading.setFont(font)
        layout.addWidget(heading)
        return group, layout

    @staticmethod
    def _form(parent: QWidget | None = None) -> QFormLayout:
        form = QFormLayout(parent)
        form.setContentsMargins(0, 0, 0, 0)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        return form

    @staticmethod
    def _error_label() -> QLabel:
        label = QLabel()
        label.setObjectName("inlineError")
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.hide()
        return label

    def _form_buttons(
        self,
        save_text: str,
        save_slot: Callable[[], None],
        cancel_slot: Callable[[], None],
    ) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        save = icon_button(save_text, "save", "primaryButton")
        save.clicked.connect(save_slot)
        cancel = icon_button("Отмена", "back")
        cancel.setObjectName("secondaryButton")
        cancel.clicked.connect(cancel_slot)
        layout.addStretch(1)
        layout.addWidget(save)
        layout.addWidget(cancel)
        return row

    @staticmethod
    def _new_id(value: str, entries: dict[str, Any]) -> str:
        key = value.strip()
        if not key.isidentifier() or key in entries:
            raise ValueError(
                "Укажите уникальный идентификатор из букв, цифр и подчёркиваний; "
                "он не должен начинаться с цифры."
            )
        return key

    @staticmethod
    def _selected_key(listing: QListWidget) -> str | None:
        item = listing.currentItem()
        if item is None:
            return None
        value = item.data(Qt.ItemDataRole.UserRole)
        return value if isinstance(value, str) else None

    @staticmethod
    def _select_key(listing: QListWidget, key: str) -> None:
        for row in range(listing.count()):
            item = listing.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == key:
                listing.setCurrentItem(item)
                return

    @staticmethod
    def _check_state(status: ScaleMapCheckStatus, message: str = "") -> str:
        return {
            ScaleMapCheckStatus.PASSED: "Проверено",
            ScaleMapCheckStatus.FAILED: message.strip() or "Ошибка проверки",
            ScaleMapCheckStatus.STALE: "Устарело",
            ScaleMapCheckStatus.PENDING: "Не проверялись",
        }[status]
