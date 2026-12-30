"""Карта выгрузки: только просмотр сохранённых весов и их привязок.

Компонент получает готовый снимок строк. Переходы выполняет страница настроек.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QBoxLayout,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QSizePolicy,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...application.check_status import ScaleMapCheckStatus
from ..widgets.icons import icon_button
from ..widgets.operator import label, table

TITLE = "Карта выгрузки"
HINT = (
    "Сохранённые весы и их привязка к 1С и ассортименту. Только просмотр: "
    "данные не читаются и не записываются."
)
EMPTY_TEXT = "Сохранённых весов нет. Добавьте весы в настройках."
NO_SELECTION_TEXT = "Выберите весы, чтобы увидеть привязку."
PLAN_TOOLTIP = "Сравнить товары и цены из 1С с каталогом выбранных весов без записи."
DISABLED_COLOR = QColor("#8a8377")
DEFAULT_SOURCE_ID = "default"
UUID_TEXT = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


@dataclass(frozen=True)
class ScaleMapCheck:
    """Проверка: подпись, состояние, время и явный статус для строки карты."""

    title: str
    state: str
    timestamp: str = ""
    status: ScaleMapCheckStatus = field(kw_only=True)


@dataclass(frozen=True)
class ScaleMapEntry:
    """Строка карты. Все поля, кроме ``id`` и ``enabled``, — для показа."""

    id: str
    scale: str
    source: str
    assortment: str
    state: str
    enabled: bool = True
    mapping_title: str = ""
    price_kind: str = ""
    checks: tuple[ScaleMapCheck, ...] = ()


class ScaleMapAction(StrEnum):
    SOURCE = "source"
    ASSORTMENT = "assortment"
    SCALE = "scale"
    PLAN = "plan"


@dataclass(frozen=True)
class ScaleMapChoice:
    action: ScaleMapAction
    entry: ScaleMapEntry


def _shown(value: str, fallback: str = "—") -> str:
    text = value.strip()
    return text or fallback


def _price_text(value: str) -> str:
    text = value.strip()
    if not text or UUID_TEXT.fullmatch(text):
        return "по отбору"
    return text


def _state_text(entry: ScaleMapEntry) -> str:
    if entry.enabled:
        return _shown(entry.state)
    state = entry.state.strip()
    if not state or state.casefold().startswith("отключ"):
        return "Отключены"
    return f"Отключены · {state}"


def _cell_state_text(entry: ScaleMapEntry) -> str:
    if not entry.enabled:
        return "Отключены"
    full = _shown(entry.state)
    if full.startswith("Ошибка проверки: "):
        failed: list[str] = []
        for check in entry.checks:
            if ScaleMapCheckStatus(check.status) is ScaleMapCheckStatus.FAILED:
                title = _shown(check.title, "Проверка")
                if title not in failed:
                    failed.append(title)
        if not failed:
            return "Ошибка"
        text = f"Ошибка: {failed[0]}"
        if len(failed) > 1:
            text += f" +{len(failed) - 1}"
        return text
    if full == "Проверки устарели":
        return "Устарело"
    if full == "Ожидание проверки":
        return "Не проверено"
    if full.startswith("Не настроено: "):
        return "Не настроено"
    return full


def _details_text(entry: ScaleMapEntry) -> str:
    lines = [
        f"Сопоставление полей: {_shown(entry.mapping_title)}",
        f"Цена: {_price_text(entry.price_kind)}",
    ]
    if not entry.enabled:
        lines.append("Весы отключены в настройках.")
    for check in entry.checks:
        line = f"{_shown(check.title, 'Проверка')}: {_shown(check.state)}"
        if check.timestamp.strip():
            line += f" · {check.timestamp.strip()}"
        lines.append(line)
    if not entry.checks:
        lines.append("Проверки: нет данных.")
    return "\n".join(lines)


def _field(entry: object, name: str) -> str:
    if not isinstance(entry, Mapping):
        return ""
    value = entry.get(name)
    return value.strip() if isinstance(value, str) else ""


def _source_label(sources: Mapping[str, object], source_id: str) -> tuple[str, bool]:
    entry = sources.get(source_id)
    if not isinstance(entry, Mapping):
        return "Источник не найден", False
    title = _field(entry, "title")
    if title:
        return title, True
    fallback = "Основная 1С" if source_id == DEFAULT_SOURCE_ID else "Источник 1С"
    return fallback, True


def _row_check_state(checks: tuple[ScaleMapCheck, ...]) -> str:
    if not checks:
        return "Ожидание проверки"
    failed: list[str] = []
    stale = False
    pending = False
    for check in checks:
        status = ScaleMapCheckStatus(check.status)
        if status is ScaleMapCheckStatus.FAILED:
            title = _shown(check.title, "Проверка")
            if title not in failed:
                failed.append(title)
        elif status is ScaleMapCheckStatus.STALE:
            stale = True
        elif status is ScaleMapCheckStatus.PENDING:
            pending = True
    if failed:
        return "Ошибка проверки: " + ", ".join(failed)
    if stale:
        return "Проверки устарели"
    if pending:
        return "Ожидание проверки"
    return "Проверено"


def scale_map_entries(
    sources: Mapping[str, object],
    mappings: Mapping[str, object],
    profiles: Mapping[str, object],
    scales: Mapping[str, object],
    checks_by_scale: Mapping[str, tuple[ScaleMapCheck, ...]],
) -> tuple[ScaleMapEntry, ...]:
    """Собрать строки карты из уже прочитанных канонических словарей.

    Ничего не читает и не пишет, не использует адреса, пароли и другие поля
    кроме названий и ссылок. Отключённые весы остаются в списке.
    """
    entries: list[ScaleMapEntry] = []
    for scale_id, raw_scale in scales.items():
        enabled = not (
            isinstance(raw_scale, Mapping) and raw_scale.get("enabled") is False
        )
        scale_label = _field(raw_scale, "name") or "Весы без названия"
        problem = ""

        profile_ref = _field(raw_scale, "profile")
        profile = profiles.get(profile_ref) if profile_ref else None
        profile_ok = isinstance(profile, Mapping)
        if not profile_ref:
            assortment = "Ассортимент не указан"
            problem = "не указан ассортимент"
        elif not profile_ok:
            assortment = "Ассортимент не найден"
            problem = "ассортимент не найден"
        else:
            assortment = _field(profile, "title") or "Ассортимент без названия"

        mapping: object = None
        mapping_title = "Сопоставление не указано"
        if profile_ok:
            mapping_ref = _field(profile, "mapping")
            mapping = mappings.get(mapping_ref) if mapping_ref else None
            if not mapping_ref:
                problem = problem or "не указано сопоставление полей"
            elif not isinstance(mapping, Mapping):
                mapping = None
                mapping_title = "Сопоставление не найдено"
                problem = problem or "сопоставление полей не найдено"
            else:
                mapping_title = _field(mapping, "title") or "Без названия"
        mapping_ok = isinstance(mapping, Mapping)

        price_kind = (
            _price_text(_field(profile, "price_kind_title"))
            if profile_ok
            else "по отбору"
        )
        profile_source = _field(profile, "source") if profile_ok else ""
        mapping_source = _field(mapping, "source") if mapping_ok else ""
        source_id = mapping_source or profile_source
        source_label = "Источник не указан"
        if source_id:
            source_label, source_found = _source_label(sources, source_id)
            if not source_found:
                problem = problem or "источник 1С не найден"
        if profile_ok and not profile_source:
            problem = problem or "не указан источник 1С"
        if mapping_ok and not mapping_source:
            problem = problem or "не указан источник 1С"
        if profile_source and mapping_source and profile_source != mapping_source:
            problem = problem or "сопоставление от другого источника 1С"
        if not source_id and profile_ok:
            problem = problem or "не указан источник 1С"

        checks = tuple(checks_by_scale.get(scale_id, ()))
        if not enabled:
            state = "Отключены"
        elif problem:
            state = f"Не настроено: {problem}"
        else:
            state = _row_check_state(checks)
        entries.append(
            ScaleMapEntry(
                scale_id,
                scale_label,
                source_label,
                assortment,
                state,
                enabled,
                mapping_title,
                price_kind,
                checks,
            )
        )
    return tuple(entries)


class ScaleMapPage(QWidget):
    """Карта сохранённых привязок внутри настроек."""

    chosen = Signal(object)
    back = Signal()

    def __init__(
        self, entries: Iterable[ScaleMapEntry], parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self._entries = tuple(entries)
        self._by_id = {entry.id: entry for entry in self._entries}
        self._choice: ScaleMapChoice | None = None
        self.setWindowTitle(TITLE)
        self.resize(620, 450)
        self._build()
        self._populate()

    @property
    def selected_entry(self) -> ScaleMapEntry | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        if item is None:
            return None
        key = item.data(Qt.ItemDataRole.UserRole)
        return self._by_id.get(key) if isinstance(key, str) else None

    @property
    def choice(self) -> ScaleMapChoice | None:
        return self._choice

    @property
    def action(self) -> ScaleMapAction | None:
        return self._choice.action if self._choice is not None else None

    def choose(self, action: ScaleMapAction | str) -> bool:
        """Закрыть карту с действием для выбранной строки."""
        entry = self.selected_entry
        if entry is None:
            return False
        chosen = ScaleMapAction(action)
        if chosen is ScaleMapAction.PLAN and not entry.enabled:
            return False
        self._choice = ScaleMapChoice(chosen, entry)
        self.chosen.emit(self._choice)
        return True

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        hint = label(HINT, "subtitle")
        self._allow_narrow_wrap(hint)
        layout.addWidget(hint)

        self.empty = label(EMPTY_TEXT, "subtitle")
        self._allow_narrow_wrap(self.empty)
        layout.addWidget(self.empty)

        self.table = table(["Весы", "1С", "Ассортимент", "Состояние"], 3)
        self.table.setWordWrap(False)
        self.table.setMinimumHeight(125)
        self.table.setAccessibleName("Сохранённые весы")
        self.table.setAccessibleDescription(
            "Стрелки выбирают весы. Кнопки ниже открывают выбранный раздел."
        )
        header = self.table.horizontalHeader()
        header.setMinimumSectionSize(72)
        for column in range(3):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(3, 156)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.overview = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        layout.addLayout(self.overview, 1)
        self.overview.addWidget(self.table, 1)

        self.details = label(NO_SELECTION_TEXT, "detail")
        self.details.setAccessibleName("Привязка выбранных весов")
        self._allow_narrow_wrap(self.details)
        self.overview.addWidget(self.details)
        self.setup = icon_button("Продолжить настройку", "settings", "primaryButton")
        self.setup.hide()
        layout.addWidget(self.setup)

        routes = QGridLayout()
        routes.setSpacing(6)
        self.open_source_button = icon_button("Открыть 1С", "source", "secondaryButton")
        self.open_source_button.setToolTip("Открыть настройки выбранного источника 1С.")
        self.open_source_button.clicked.connect(
            lambda: self.choose(ScaleMapAction.SOURCE)
        )
        self.open_assortment_button = icon_button(
            "Открыть ассортимент", "catalog", "secondaryButton"
        )
        self.open_assortment_button.setToolTip(
            "Открыть настройки выбранного ассортимента."
        )
        self.open_assortment_button.clicked.connect(
            lambda: self.choose(ScaleMapAction.ASSORTMENT)
        )
        self.open_scale_button = icon_button("Открыть весы", "scale", "secondaryButton")
        self.open_scale_button.setToolTip("Открыть настройки выбранных весов.")
        self.open_scale_button.clicked.connect(
            lambda: self.choose(ScaleMapAction.SCALE)
        )
        routes.addWidget(self.open_source_button, 0, 0)
        routes.addWidget(self.open_assortment_button, 0, 1)
        routes.addWidget(self.open_scale_button, 1, 0)
        routes.setColumnStretch(2, 1)
        layout.addLayout(routes)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.plan_button = icon_button("План записи", "view", "secondaryButton")
        self.plan_button.setToolTip(PLAN_TOOLTIP)
        self.plan_button.clicked.connect(lambda: self.choose(ScaleMapAction.PLAN))
        actions.addWidget(self.plan_button)
        actions.addStretch(1)
        self.close_button = icon_button("Назад", "back")
        self.close_button.setToolTip("Закрыть карту без действий.")
        self.close_button.clicked.connect(self.back.emit)
        actions.addWidget(self.close_button)
        layout.addLayout(actions)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        wide = self.width() >= 820
        self.overview.setDirection(
            QBoxLayout.Direction.LeftToRight
            if wide
            else QBoxLayout.Direction.TopToBottom
        )
        self.overview.setStretch(1, 1 if wide else 0)
        self.overview.setStretch(0, 2 if wide else 1)

    @staticmethod
    def _allow_narrow_wrap(widget: QWidget) -> None:
        policy = widget.sizePolicy()
        policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
        widget.setSizePolicy(policy)

    def _populate(self) -> None:
        self.table.setRowCount(0)
        for entry in self._entries:
            row = self.table.rowCount()
            self.table.insertRow(row)
            values = (
                entry.scale,
                entry.source,
                entry.assortment,
                _cell_state_text(entry),
            )
            tips = (
                _shown(entry.scale),
                _shown(entry.source),
                _shown(entry.assortment),
                _state_text(entry),
            )
            for column, (value, tip) in enumerate(zip(values, tips, strict=True)):
                item = QTableWidgetItem(_shown(value))
                item.setToolTip(tip)
                item.setData(Qt.ItemDataRole.UserRole, entry.id)
                if not entry.enabled:
                    item.setForeground(DISABLED_COLOR)
                self.table.setItem(row, column, item)
        if self._entries:
            self.empty.hide()
            self.details.show()
            self.table.selectRow(0)
        else:
            self.empty.show()
            self.table.hide()
            self.details.hide()
            for button in (
                self.open_source_button,
                self.open_assortment_button,
                self.open_scale_button,
                self.plan_button,
            ):
                button.hide()
        self._selection_changed()

    def _selection_changed(self) -> None:
        entry = self.selected_entry
        if entry is None:
            self.details.setText(NO_SELECTION_TEXT)
        else:
            self.details.setText(_details_text(entry))
        enabled = entry is not None
        for button in (
            self.open_source_button,
            self.open_assortment_button,
            self.open_scale_button,
        ):
            button.setEnabled(enabled)
        self.plan_button.setEnabled(entry is not None and entry.enabled)
        if enabled and not entry.enabled:
            self.plan_button.setToolTip("Весы отключены: план записи недоступен.")
        else:
            self.plan_button.setToolTip(PLAN_TOOLTIP)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.back.emit()
            return
        super().keyPressEvent(event)
