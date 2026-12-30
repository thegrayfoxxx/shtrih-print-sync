"""Администратор запрашивает план у службы и отдельно разрешает запись."""

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QSpinBox,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...domain.schedule import Schedule
from ...domain.settings import Settings
from ...domain.timezones import iana_timezone
from ...infrastructure.storage.automation import (
    AutomationStore,
    Rule,
    State,
    fingerprint,
)
from ...infrastructure.storage.config import parse_settings
from ...infrastructure.storage.files import operation_lock
from ...infrastructure.storage.settings import SettingsStore
from ...presentation.journal import local_time
from ..widgets.icons import icon_button
from ..widgets.operator import label, table
from .forms import FormTools
from .service import ACTIONS, ServicePanel

PHASE = {
    "off": "Выключено",
    "test": "Ожидает проверки",
    "ready": "План готов",
    "on": "Включено",
}
ERRORS = (ValueError, KeyError, TypeError, OSError, sqlite3.Error)


def _time(value: int) -> str:
    return f"{value // 60:02}:{value % 60:02}"


def _minute(text: str) -> int:
    try:
        hour, minute = map(int, text.strip().split(":"))
        if 0 <= hour < 24 and 0 <= minute < 60:
            return hour * 60 + minute
    except ValueError:
        pass
    raise ValueError("Введите время в формате ЧЧ:ММ.")


def _summary(state: State) -> str:
    now = datetime.now(UTC)
    if not state.heartbeat or now - datetime.fromisoformat(state.heartbeat) > timedelta(
        minutes=2
    ):
        return "Служба ещё не подтвердила связь с этим профилем. Проверьте её состояние и учётную запись."
    if state.paused(now):
        return f"Пауза до {local_time(state.pause)}."
    upcoming = [
        future
        for rule in state.rules.values()
        if rule.phase == "on"
        if (future := rule.spec.slots(now)[1]) is not None
    ]
    return state.status + (
        f". Следующий запуск: {local_time(min(upcoming).isoformat())}"
        if upcoming
        else ". Нет активных расписаний."
    )


class RuleEditor(QWidget, FormTools):
    submitted = Signal()
    cancelled = Signal()

    def __init__(self, settings: Settings, spec: Schedule | None, parent: QWidget):
        super().__init__(parent)
        self.settings = settings
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        panel, content = self._panel(
            "Изменить расписание" if spec else "Новое расписание"
        )
        layout.addWidget(panel)
        form = self._form()
        content.addLayout(form)
        self.name = QLineEdit(spec.name if spec else "")
        self.name.setAccessibleName("Название расписания")
        form.addRow("Название", self.name)
        self._targets(form, spec)
        for caption, build in (
            ("Когда выгружать", self._timing),
            ("Защита от ошибок", self._policy),
        ):
            panel, content = self._panel(caption)
            layout.addWidget(panel)
            form = self._form()
            content.addLayout(form)
            build(form, spec)
        self.navigation = QWidget(self)
        footer = QVBoxLayout(self.navigation)
        footer.setContentsMargins(10, 0, 10, 8)
        self.error = self._error_label()
        footer.addWidget(self.error)
        row = QHBoxLayout()
        self.cancel = icon_button("Отмена", "back")
        self.cancel.clicked.connect(self.cancelled.emit)
        row.addWidget(self.cancel)
        row.addStretch()
        self.save = icon_button("Сохранить и проверить", "save", "primaryButton")
        self.save.setToolTip("Сохранить и проверить без записи на весы")
        self.save.clicked.connect(self._submit)
        row.addWidget(self.save)
        footer.addLayout(row)

    def _targets(self, form: QFormLayout, spec: Schedule | None) -> None:
        self.targets = QListWidget()
        self.targets.setAccessibleName("Весы и группы")
        self.targets.setFixedHeight(110)
        for kind, choices in (
            ("groups", self.settings.scale_groups),
            ("scales", self.settings.scales),
        ):
            for key, choice in choices.items():
                prefix = "Группа" if kind == "groups" else "Весы"
                item = QListWidgetItem(f"{prefix}: {choice.name} ({key})", self.targets)
                item.setData(Qt.ItemDataRole.UserRole, (kind, key))
                item.setCheckState(
                    Qt.CheckState.Checked
                    if spec and key in getattr(spec, kind)
                    else Qt.CheckState.Unchecked
                )
        form.addRow("Назначение", self.targets)

    def _timing(self, form: QFormLayout, spec: Schedule | None) -> None:
        self.mode = QComboBox()
        self.mode.setAccessibleName("Режим автовыгрузки")
        for text, value in (
            ("В заданное время", "fixed"),
            ("Каждые N минут", "interval"),
            ("При изменениях в 1С", "changes"),
        ):
            self.mode.addItem(text, value)
        form.addRow("Режим", self.mode)
        days = QHBoxLayout()
        self.days = []
        for index, name in enumerate("Пн Вт Ср Чт Пт Сб Вс".split()):
            day = QCheckBox(name)
            day.setChecked(spec is None or index in spec.days)
            days.addWidget(day)
            self.days.append(day)
        form.addRow("Дни начала", days)
        self.zone = QLineEdit(spec.timezone if spec else "Europe/Moscow")
        self.zone.setAccessibleName("Часовой пояс графика")
        form.addRow("Часовой пояс графика", self.zone)
        self.times = QLineEdit(
            ", ".join(map(_time, spec.times)) if spec else "07:30, 15:00"
        )
        self.times.setAccessibleName("Время запуска через запятую")
        form.addRow("Время через запятую", self.times)
        self.start = QLineEdit(_time(spec.start) if spec else "00:00")
        self.end = QLineEdit(_time(spec.end) if spec else "00:00")
        self.start.setAccessibleName("Начало окна выгрузки")
        self.end.setAccessibleName("Конец окна выгрузки")
        form.addRow("Начало окна", self.start)
        form.addRow("Конец (равны — сутки)", self.end)
        self.minutes = QSpinBox()
        self.minutes.setRange(1, 1440)
        self.minutes.setValue(spec.minutes if spec else 5)
        interval = QLabel()
        form.addRow(interval, self.minutes)

        def mode_changed():
            fixed = self.mode.currentData() == "fixed"
            form.setRowVisible(self.times, fixed)
            for field in (self.start, self.end, self.minutes):
                form.setRowVisible(field, not fixed)
            interval.setText(
                "Проверять 1С каждые, мин"
                if self.mode.currentData() == "changes"
                else "Выгружать каждые, мин"
            )
            self.minutes.setAccessibleName(interval.text())

        self.mode.currentIndexChanged.connect(mode_changed)
        self.mode.setCurrentIndex(self.mode.findData(spec.mode if spec else "fixed"))
        mode_changed()

    def _policy(self, form: QFormLayout, spec: Schedule | None) -> None:
        self.percent = QSpinBox()
        self.share = QSpinBox()
        for field, value in (
            (self.percent, spec.percent if spec else 30),
            (self.share, spec.share if spec else 20),
        ):
            field.setRange(1, 100)
            field.setValue(value)
        form.addRow("Изменение цены от, %", self.percent)
        form.addRow("Доля таких товаров от, %", self.share)
        self.percent.setAccessibleName("Изменение цены в процентах")
        self.share.setAccessibleName("Доля товаров в процентах")
        self.reaction = QComboBox()
        self.reaction.setAccessibleName("Действие при массовой переоценке")
        for text, value in (
            ("Остановить", "stop"),
            ("Предупредить и продолжить", "warn"),
            ("Только запись в журнал", "log"),
        ):
            self.reaction.addItem(text, value)
        self.reaction.setCurrentIndex(
            self.reaction.findData(spec.reaction if spec else "stop")
        )
        form.addRow("Массовая переоценка", self.reaction)
        self.delete = QCheckBox("Удалять исчезнувшие ПЛУ")
        self.delete.setChecked(bool(spec and spec.delete_missing))
        form.addRow(self.delete)
        form.addRow(
            label(
                "Удаление возможно после двух проверок и только для ПЛУ, созданных автоматически. Массовое удаление блокируется."
            )
        )
        form.addRow(
            label(
                "После сохранения служба проверит данные без записи на весы. Расписание останется выключенным до подтверждения."
            )
        )

    def _submit(self) -> None:
        selected: dict[str, list[str]] = {"scales": [], "groups": []}
        for index in range(self.targets.count()):
            item = self.targets.item(index)
            if item and item.checkState() == Qt.CheckState.Checked:
                kind, key = item.data(Qt.ItemDataRole.UserRole)
                selected[kind].append(key)
        try:
            fixed = self.mode.currentData() == "fixed"
            self.spec = Schedule(
                name=self.name.text().strip(),
                mode=self.mode.currentData(),
                scales=tuple(selected["scales"]),
                groups=tuple(selected["groups"]),
                days=tuple(i for i, d in enumerate(self.days) if d.isChecked()),
                timezone=self.zone.text().strip(),
                times=tuple(sorted(set(map(_minute, self.times.text().split(",")))))
                if fixed
                else (450,),
                start=0 if fixed else _minute(self.start.text()),
                end=0 if fixed else _minute(self.end.text()),
                minutes=self.minutes.value(),
                percent=self.percent.value(),
                share=self.share.value(),
                reaction=self.reaction.currentData(),
                delete_missing=self.delete.isChecked(),
            )
            self.spec.targets(self.settings)
        except ValueError as error:
            self.error.setText(str(error))
            self.error.show()
            return
        self.submitted.emit()


class AutomationPanel(QWidget, FormTools):
    editing_changed = Signal()
    open_scales = Signal()

    def __init__(self, storage: SettingsStore):
        super().__init__()
        self.storage = storage
        self.store = AutomationStore(storage.path.parent)
        self.state = State()
        self.editor: RuleEditor | None = None
        self.pending: Callable[[], None] | None = None
        self.navigation = QWidget(self)
        self.footer = QVBoxLayout(self.navigation)
        self.footer.setContentsMargins(0, 0, 0, 0)
        self.navigation.hide()
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(0, 0, 0, 0)
        self.overview = QWidget()
        self.body.addWidget(self.overview)
        layout = QVBoxLayout(self.overview)
        layout.setContentsMargins(0, 0, 0, 0)
        self.buttons = {}
        self.status = label("")
        self._schedules(layout)
        self._service(layout)
        self.events, content = self._panel("Последние события")
        layout.addWidget(self.events)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setFixedHeight(145)
        self.log.setAccessibleName("События автовыгрузки")
        content.addWidget(self.log)
        self._confirmation()
        timer = QTimer(self)
        timer.timeout.connect(self._refresh_test)
        timer.start(3000)

    def _service(self, layout: QVBoxLayout):
        panel, content = self._panel("Служба Windows")
        layout.addWidget(panel)
        self.service = ServicePanel(self.store)
        self.service.changed.connect(self._refresh)
        self.service.confirmation.connect(self._service_confirmation)
        content.addWidget(self.service)
        self.held = QComboBox()
        self.held.setAccessibleName("Весы для сверки ПЛУ")
        content.addWidget(self.held)
        self._buttons(
            content,
            ("Обновить", "refresh"),
            ("Пауза 30 мин", "later"),
            ("Возобновить", "success"),
            ("Сверка ПЛУ", "scale"),
        )
        self.cashier = QCheckBox("Разрешить кассиру паузу на 30 минут")
        self.cashier.clicked.connect(lambda: self._action("Права"))
        content.addWidget(self.cashier)

    def _schedules(self, layout: QVBoxLayout):
        panel, content = self._panel("Расписания")
        layout.addWidget(panel)
        content.addWidget(self.status)
        self.rules = table(["Расписание", "По плану", "Состояние", "Весы и группы"], 0)
        self.rules.setAccessibleName("Расписания автовыгрузки")
        self.rules.setColumnWidth(1, 120)
        self.rules.setColumnWidth(2, 148)
        self.rules.setColumnWidth(3, 175)
        self.rules.setMinimumHeight(120)
        self.rules.itemSelectionChanged.connect(self._show_rule)
        content.addWidget(self.rules)
        self.empty = label(
            "Добавьте расписание, выберите весы и время. Проверка проходит без записи. Она начнётся, когда служба подключится."
        )
        content.addWidget(self.empty)
        self.setup = icon_button("Открыть весы", "scale", "secondaryButton")
        self.setup.clicked.connect(self.open_scales.emit)
        self.setup.hide()
        content.addWidget(self.setup, 0, Qt.AlignmentFlag.AlignLeft)
        self.report = label("")
        self.report.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.report.setAccessibleName("Проверка расписания")
        content.addWidget(self.report)
        self._buttons(
            content, ("Добавить", "add"), ("Изменить", "edit"), ("Удалить", "remove")
        )
        self._buttons(
            content,
            ("Проверить", "diagnostics"),
            ("Включить", "success"),
            ("Отключить", "close"),
        )

    def _confirmation(self):
        self.prompt, content = self._panel("Подтверждение действия")
        self.body.addWidget(self.prompt)
        self.question = label("")
        content.addWidget(self.question)
        row = self._actions(content)
        self.back = icon_button("Отмена", "back")
        self.back.clicked.connect(self._dismiss)
        row.addWidget(self.back)
        row.addStretch()
        self.confirm = icon_button("Подтвердить", "success", "primaryButton")
        self.confirm.clicked.connect(self._confirmed)
        row.addWidget(self.confirm)
        self.prompt.hide()

    def _buttons(self, layout: QVBoxLayout, *items: tuple[str, str]) -> None:
        row = self._actions(layout)
        for name, icon in items:
            role = {
                "Добавить": "primaryButton",
                "Включить": "primaryButton",
                "Удалить": "dangerButton",
            }.get(name, "secondaryButton")
            button = icon_button(name, icon, role)
            button.clicked.connect(lambda checked=False, name=name: self._action(name))
            self.buttons[name] = button
            row.addWidget(button)
        row.addStretch()

    def showEvent(self, event):
        super().showEvent(event)
        if self.editor is None and self.isEnabled():
            self._action("Обновить")

    def hideEvent(self, event):
        if self.pending:
            self._dismiss()
        super().hideEvent(event)

    def _refresh(self):
        if self.overview.isVisible() and self.isEnabled():
            self._action("Состояние")

    def _refresh_test(self) -> None:
        if any(rule.phase == "test" for rule in self.state.rules.values()):
            self._refresh()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.rules.setColumnHidden(3, self.width() < 680)

    def selected_rule(self) -> str | None:
        items = self.rules.selectedItems()
        return items[0].data(Qt.ItemDataRole.UserRole) if items else None

    def _show_rule(self) -> None:
        rule = self.state.rules.get(self.selected_rule())
        self.rules.setVisible(bool(self.state.rules))
        self.report.setVisible(bool(rule))
        self.empty.setVisible(not self.state.rules)
        self.report.setText(self._details(rule) if rule else "")
        phase = rule.phase if rule else ""
        for name, visible in (
            ("Изменить", bool(rule)),
            ("Удалить", bool(rule)),
            ("Проверить", bool(rule) and phase != "test"),
            ("Включить", phase == "ready"),
            ("Отключить", phase in ("on", "test")),
        ):
            self.buttons[name].setVisible(visible)
            self.buttons[name].setEnabled(visible)
        self.buttons["Отключить"].setText(
            "Отменить проверку" if phase == "test" else "Отключить"
        )

    def _details(self, rule: Rule) -> str:
        spec = rule.spec
        mode = {
            "fixed": "По времени",
            "changes": "При изменениях 1С",
            "interval": "По интервалу",
        }[spec.mode]
        if spec.mode == "fixed":
            timing = ", ".join(map(_time, spec.times))
        else:
            window = (
                "круглосуточно"
                if spec.start == spec.end == 0
                else f"{_time(spec.start)}–{_time(spec.end)}"
            )
            timing = f"{window}, каждые {spec.minutes} мин"
        days = (
            "ежедневно"
            if len(spec.days) == 7
            else " ".join("Пн Вт Ср Чт Пт Сб Вс".split()[i] for i in spec.days)
        )
        deletion = " · УДАЛЕНИЕ ВКЛЮЧЕНО" if spec.delete_missing else ""
        reaction = {
            "stop": "остановить",
            "warn": "предупредить",
            "log": "записать в журнал",
        }[spec.reaction]
        targets = self._targets(spec)
        return (
            f"{spec.name} · {PHASE[rule.phase]}\n{targets}\n"
            f"{mode}: {days}, {timing} ({spec.timezone}){deletion}\n"
            f"Изменение цены от {spec.percent}% у {spec.share}% товаров и более: {reaction}.\n{rule.report}"
        ).strip()

    def _edit(self, key: str, rule: Rule | None) -> None:
        raw = self.storage.read()
        settings = parse_settings(raw)
        if not settings.scales:
            self.status.setText("Сначала добавьте весы и включите их в выгрузку.")
            self.status.show()
            self.setup.show()
            self.empty.hide()
            return
        editor = RuleEditor(settings, rule.spec if rule else None, self)
        self.editor = editor
        self.overview.hide()
        self.body.addWidget(editor)
        self.footer.addWidget(editor.navigation)
        self.navigation.show()
        editor.cancelled.connect(self._close_editor)
        editor.submitted.connect(lambda: self._save_editor(key, fingerprint(raw)))
        self.editing_changed.emit()
        editor.name.setFocus()

    def _save_editor(self, key: str, config: str) -> None:
        editor = self.editor
        if not editor or not self.isEnabled():
            return
        try:
            if config != fingerprint(self.storage.read()):
                raise ValueError("Настройки изменились. Откройте расписание заново.")
            self.store.request(key, editor.spec, config)
        except ERRORS as error:
            editor.error.setText(
                str(error)
                if isinstance(error, ValueError)
                else "Не удалось сохранить расписание."
            )
            editor.error.show()
            return
        self._close_editor()
        self._action("Состояние", selected=key)

    def _close_editor(self):
        if self.editor:
            self.navigation.hide()
            self.footer.removeWidget(self.editor.navigation)
            self.editor.navigation.hide()
            self.editor.navigation.deleteLater()
            self.editor.hide()
            self.body.removeWidget(self.editor)
            self.editor.deleteLater()
            self.editor = None
        self.overview.show()
        self.editing_changed.emit()
        self.buttons["Добавить"].setFocus()

    def _action(self, name: str, *, selected: str | None = None) -> None:
        try:
            if (
                not self.isEnabled()
                or self.service.pending not in ("", "Status")
                or self.pending
                or self.editor
            ):
                return
            if name == "Обновить":
                self.service.refresh()
            key = selected or self.selected_rule()
            rule = self.state.rules.get(key)
            if name == "Добавить":
                return self._edit(uuid4().hex, None)
            if name == "Изменить" and key and rule:
                return self._edit(key, rule)
            if (
                key
                and rule
                and name in ("Проверить", "Включить", "Удалить", "Отключить")
            ):
                self._rule_action(name, key, rule)
                if self.pending:
                    return
            elif name == "Права":
                with self.store.edit() as state:
                    state.cashier = self.cashier.isChecked()
            elif name in ("Пауза 30 мин", "Возобновить"):
                self.store.pause(0 if name == "Возобновить" else 30, admin=True)
            elif name == "Сверка ПЛУ":
                return self._resolve()
            self._reload(key)
        except ERRORS as error:
            self.status.show()
            self.status.setText(
                str(error)
                if isinstance(error, ValueError)
                else "Проверьте доступность настроек, журнала и занятость весов."
            )

    def _rule_action(self, name: str, key: str, rule: Rule) -> None:
        def check():
            self.store.request(key, rule.spec, fingerprint(self.storage.read()))

        if name == "Проверить":
            if rule.phase == "on":
                self._ask(
                    "Проверить",
                    f"Расписание «{rule.spec.name}» будет отключено до нового подтверждения.",
                    check,
                )
            else:
                check()
        elif name == "Включить":
            self._ask(
                "Включить",
                f"Разрешить запись по расписанию «{rule.spec.name}» со следующего запуска?\n"
                + self._details(rule),
                lambda: self.store.activate(
                    key, rule.revision, fingerprint(self.storage.read())
                ),
            )
        elif name == "Удалить":
            self._ask(
                "Удалить расписание",
                f"Удалить расписание «{rule.spec.name}»? Товары на весах сохранятся.",
                lambda: self.store.disable(key, remove=True),
            )
        elif name == "Отключить":
            self.store.disable(key)

    def _service_confirmation(self, action: str, detail: str):
        self._ask(ACTIONS[action], detail, lambda: self.service.confirmed(action))

    def _ask(self, action: str, text: str, callback: Callable[[], None]) -> None:
        self.pending = callback
        self.question.setText(text)
        self.confirm.setText(action)
        self.overview.hide()
        self.prompt.show()
        self.back.setFocus()

    def _dismiss(self):
        self.pending = None
        self.prompt.hide()
        self.overview.show()

    def _confirmed(self):
        callback = self.pending
        self._dismiss()
        if not callback or not self.isEnabled():
            return
        try:
            callback()
            self._refresh()
        except ERRORS as error:
            self.status.show()
            self.status.setText(
                str(error)
                if isinstance(error, ValueError)
                else "Не удалось выполнить действие. Проверьте доступ к настройкам и занятость весов."
            )

    def _resolve(self) -> None:
        address = self.held.currentData()
        device = self.store.devices().get(address)
        if not device or not device.hold:
            self._refresh()
            return
        unresolved = self.store.unresolved(address)

        def review():
            with operation_lock("exchange"):
                if (
                    self.store.devices().get(address) != device
                    or self.store.unresolved(address) != unresolved
                ):
                    raise ValueError(
                        "Состояние весов изменилось. Повторите сверку ПЛУ."
                    )
                self.store.resolve(address, parse_settings(self.storage.read()))

        self._ask(
            "Подтвердить сверку",
            f"{address}: {device.hold}\nВы вручную сверили ПЛУ и план? Расписания с этими весами будут отключены до повторной проверки.",
            review,
        )

    def _targets(self, spec: Schedule) -> str:
        names = []
        for key in spec.scales:
            scale = self._settings.scales.get(key) if self._settings else None
            names.append(f"{scale.name} ({key})" if scale else f"Весы: {key}")
        for key in spec.groups:
            group = self._settings.scale_groups.get(key) if self._settings else None
            names.append(f"Группа: {group.name} ({key})" if group else f"Группа: {key}")
        return ", ".join(names)

    def _fill_rules(self, key: str | None):
        try:
            self._settings = (
                parse_settings(self.storage.read()) if self.state.rules else None
            )
        except ERRORS:
            self._settings = None
        now = datetime.now(UTC)
        previous = self.rules.blockSignals(True)
        first_load = self.rules.rowCount() == 0
        try:
            self.rules.setRowCount(0)
            self.rules.setRowCount(len(self.state.rules))
            for row, (ident, rule) in enumerate(self.state.rules.items()):
                spec = rule.spec
                future = spec.slots(now)[1] if rule.phase == "on" else None
                timing = "—"
                if future:
                    timing = future.astimezone(iana_timezone(spec.timezone)).strftime(
                        "%d.%m %H:%M"
                    )
                    if spec.mode == "changes":
                        timing = f"Проверка {timing}"
                for column, value in enumerate(
                    (spec.name, timing, PHASE[rule.phase], self._targets(spec))
                ):
                    item = QTableWidgetItem(value)
                    item.setData(Qt.ItemDataRole.UserRole, ident)
                    item.setToolTip(
                        f"{value} · {spec.timezone}" if column == 1 else value
                    )
                    self.rules.setItem(row, column, item)
                if ident == key or (first_load and key is None and row == 0):
                    self.rules.selectRow(row)
        finally:
            self.rules.blockSignals(previous)

    def _reload(self, key: str | None) -> None:
        self.state = self.store.read()
        self.setup.hide()
        self.status.setText(
            _summary(self.state) if self.state.rules or self.state.pause else ""
        )
        self.status.setVisible(bool(self.status.text()))
        self.cashier.setChecked(self.state.cashier)
        paused = self.state.paused(datetime.now(UTC))
        self.buttons["Пауза 30 мин"].setVisible(
            not paused and any(r.phase == "on" for r in self.state.rules.values())
        )
        self.buttons["Возобновить"].setVisible(paused)
        self._fill_rules(key)
        self._show_rule()
        if self.state.rules and self.selected_rule() is None:
            self.status.setText(
                "Расписание больше не доступно. Выберите строку в таблице."
            )
            self.status.show()
        details = []
        devices = self.store.devices()
        previous = self.held.currentData()
        self.held.clear()
        for address, device in devices.items():
            if device.hold:
                self.held.addItem(address, address)
            checked = local_time(device.checked) if device.checked else "—"
            synced = local_time(device.synced) if device.synced else "—"
            details.append(
                f"{address}: {device.hold or device.message}\nПроверка: {checked} · Выгрузка: {synced}"
                f" · Проверок без изменений подряд: {device.unchanged}"
            )
        self.held.setCurrentIndex(max(0, self.held.findData(previous)))
        self.held.setVisible(self.held.count() > 1)
        self.buttons["Сверка ПЛУ"].setVisible(self.held.count() > 0)
        self.log.setPlainText("\n".join(details + self.state.notices))
        self.events.setVisible(bool(details or self.state.notices))


class AutomationStatus(QWidget):
    def __init__(self, storage: SettingsStore):
        super().__init__()
        self.on_exchange_page = True
        self.store = AutomationStore(storage.path.parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(22, 4, 22, 4)
        self.text = label("")
        row.addWidget(self.text, 1)
        self.pause = icon_button("Пауза 30 мин", "later")
        self.pause.setToolTip(
            "Приостановить новые запуски на 30 минут. Начатая запись завершится."
        )
        self.pause.clicked.connect(self._pause)
        row.addWidget(self.pause)
        timer = QTimer(self)
        timer.timeout.connect(self.refresh)
        timer.start(10000)
        self.refresh()

    def _pause(self):
        try:
            self.store.pause(30, admin=False)
        except ERRORS:
            self.text.setText("Не удалось приостановить расписание.")
            return
        self.refresh()

    def refresh(self):
        if not self.on_exchange_page:
            self.hide()
            return
        try:
            state = self.store.read()
            self.setVisible(bool(state.rules))
            if not state.rules:
                return
            text = _summary(state)
            devices = self.store.devices()
            if held := [address for address, device in devices.items() if device.hold]:
                text += f" Требуется сверка ПЛУ: {held[0]}."
                if len(held) > 1:
                    text += f" Ещё устройств: {len(held) - 1}."
            elif failed := next((d for d in devices.values() if d.failed), None):
                text += " Ошибка: " + failed.message.partition("\n")[0][:130]
            elif state.notices:
                text += " " + state.notices[0].splitlines()[0][:130]
            self.text.setText("Автовыгрузка · " + text)
            self.pause.setVisible(state.cashier and not state.paused(datetime.now(UTC)))
        except ERRORS:
            self.show()
            self.pause.hide()
            self.text.setText("Автовыгрузка: не удалось прочитать состояние.")
