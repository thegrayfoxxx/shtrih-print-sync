"""Администратор запрашивает план у службы и отдельно разрешает запись."""

import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ...domain.schedule import Schedule
from ...domain.settings import Settings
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
from ..widgets.operator import label
from .service import ServicePanel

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
        return "Нет сигнала службы. Проверьте её установку и учётную запись."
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


class RuleEditor(QDialog):
    def __init__(self, settings: Settings, spec: Schedule | None, parent: QWidget):
        super().__init__(parent)
        self.setWindowTitle("Расписание автовыгрузки")
        self.resize(620, 640)
        self.settings = settings
        layout = QVBoxLayout(self)
        area = QScrollArea()
        area.setWidgetResizable(True)
        body = QWidget()
        area.setWidget(body)
        layout.addWidget(area)
        form = QFormLayout(body)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.name = QLineEdit(spec.name if spec else "")
        form.addRow("Название", self.name)
        self._targets(form, spec)
        self._timing(form, spec)
        self._policy(form, spec)
        self.error = label("")
        layout.addWidget(self.error)
        button = QPushButton("Сохранить и проверить без записи")
        button.clicked.connect(self._submit)
        layout.addWidget(button)

    def _targets(self, form: QFormLayout, spec: Schedule | None) -> None:
        self.targets = QListWidget()
        self.targets.setAccessibleName("Весы и группы")
        self.targets.setMinimumHeight(110)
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
        form.addRow("Часовой пояс графика", self.zone)
        self.times = QLineEdit(
            ", ".join(map(_time, spec.times)) if spec else "07:30, 15:00"
        )
        form.addRow("Время через запятую", self.times)
        self.start = QLineEdit(_time(spec.start) if spec else "00:00")
        self.end = QLineEdit(_time(spec.end) if spec else "00:00")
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
        self.reaction = QComboBox()
        for text, value in (
            ("Остановить", "stop"),
            ("Предупредить и продолжить", "warn"),
            ("Продолжить с записью в журнал", "log"),
        ):
            self.reaction.addItem(text, value)
        self.reaction.setCurrentIndex(
            self.reaction.findData(spec.reaction if spec else "stop")
        )
        form.addRow("Массовая переоценка", self.reaction)
        self.delete = QCheckBox("Удалять исчезнувшие ПЛУ после двух проверок")
        self.delete.setChecked(bool(spec and spec.delete_missing))
        form.addRow(self.delete)
        form.addRow(
            label(
                "Только созданные автоматикой ПЛУ. Массовое удаление блокируется. Изменение правила выключит его до нового подтверждения."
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
            return
        self.accept()


class AutomationDialog(QDialog):
    def __init__(self, storage: SettingsStore, parent: QWidget):
        super().__init__(parent)
        self.storage = storage
        self.store = AutomationStore(storage.path.parent)
        self.setWindowTitle("Автовыгрузка")
        self.resize(730, 540)
        layout = QVBoxLayout(self)
        self.service = ServicePanel(self.store)
        self.service.changed.connect(lambda: self._reload(self.rules.currentData()))
        layout.addWidget(self.service)
        self.status = label("")
        layout.addWidget(self.status)
        self.rules = QComboBox()
        self.rules.setAccessibleName("Расписание")
        self.rules.currentIndexChanged.connect(self._show_rule)
        layout.addWidget(self.rules)
        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        self.report.setAccessibleName("Проверка расписания")
        layout.addWidget(self.report)
        self.buttons = {}
        for names in (
            ("Добавить", "Изменить", "Проверить", "Включить", "Отключить", "Удалить"),
            ("Обновить", "Пауза 30 мин", "Возобновить", "Сверка ПЛУ"),
        ):
            row = QHBoxLayout()
            for name in names:
                button = QPushButton(name)
                button.clicked.connect(
                    lambda checked=False, name=name: self._action(name)
                )
                self.buttons[name] = button
                row.addWidget(button)
            layout.addLayout(row)
        self.cashier = QCheckBox("Разрешить кассиру приостанавливать обмен на 30 минут")
        self.cashier.clicked.connect(lambda: self._action("Права"))
        layout.addWidget(self.cashier)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setAccessibleName("События автовыгрузки")
        layout.addWidget(self.log)
        self.state = State()
        self._action("Обновить")
        timer = QTimer(self)
        timer.timeout.connect(self._refresh_test)
        timer.start(3000)

    def reject(self) -> None:
        if not self.service.pending:
            super().reject()

    def _refresh_test(self) -> None:
        if any(rule.phase == "test" for rule in self.state.rules.values()):
            self._action("Обновить")

    def _show_rule(self) -> None:
        rule = self.state.rules.get(self.rules.currentData())
        self.report.setPlainText(
            self._details(rule)
            if rule
            else "Добавьте расписание. Для проверки требуется служба Windows."
        )
        for name in ("Изменить", "Проверить", "Включить", "Отключить", "Удалить"):
            self.buttons[name].setEnabled(
                bool(rule and (name != "Включить" or rule.phase == "ready"))
            )

    def _details(self, rule: Rule) -> str:
        spec = rule.spec
        mode = {
            "fixed": "По времени",
            "changes": "При изменениях 1С",
            "interval": "По интервалу",
        }[spec.mode]
        timing = (
            ", ".join(map(_time, spec.times))
            if spec.mode == "fixed"
            else f"{_time(spec.start)}–{_time(spec.end)} каждые {spec.minutes} мин"
        )
        days = " ".join("Пн Вт Ср Чт Пт Сб Вс".split()[i] for i in spec.days)
        deletion = " · УДАЛЕНИЕ ВКЛЮЧЕНО" if spec.delete_missing else ""
        return f"{mode}: {days}, {timing} ({spec.timezone}){deletion}\n{rule.report}"

    def _request(self, name: str, key: str, rule: Rule | None) -> str:
        raw = self.storage.read()
        if name == "Проверить" and rule:
            if rule.phase == "on" and not self._confirm(
                "Проверка отключит расписание до нового подтверждения. Продолжить?"
            ):
                return key
            spec = rule.spec
        else:
            editor = RuleEditor(
                parse_settings(raw),
                rule.spec if rule and name == "Изменить" else None,
                self,
            )
            if not editor.exec():
                return key
            spec = editor.spec
        if name == "Добавить":
            key = uuid4().hex
        self.store.request(key, spec, fingerprint(raw))
        return key

    def _action(self, name: str) -> None:
        try:
            if self.service.pending not in ("", "Status"):
                return
            if name == "Обновить":
                self.service.refresh()
            key = self.rules.currentData()
            rule = self.state.rules.get(key)
            if name in ("Добавить", "Изменить", "Проверить"):
                key = self._request(name, key, rule)
            elif name == "Включить" and rule:
                if self._confirm(
                    "Разрешить автоматическую запись на указанные весы со следующего запуска?\n"
                    + self._details(rule)
                ):
                    self.store.activate(
                        key, rule.revision, fingerprint(self.storage.read())
                    )
            elif name in ("Отключить", "Удалить"):
                if name == "Отключить" or self._confirm("Удалить расписание?"):
                    self.store.disable(key, remove=name == "Удалить")
            elif name == "Права":
                with self.store.edit() as state:
                    state.cashier = self.cashier.isChecked()
            elif name in ("Пауза 30 мин", "Возобновить"):
                self.store.pause(0 if name == "Возобновить" else 30, admin=True)
            elif name == "Сверка ПЛУ":
                self._resolve()
            self._reload(key)
        except ERRORS as error:
            self.status.setText(
                str(error)
                if isinstance(error, ValueError)
                else "Проверьте доступность настроек, журнала и занятость весов."
            )

    def _confirm(self, text: str) -> bool:
        return (
            QMessageBox.question(
                self,
                "Автовыгрузка",
                text,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            == QMessageBox.StandardButton.Yes
        )

    def _resolve(self) -> None:
        for address, device in self.store.devices().items():
            if device.hold and self._confirm(
                f"{address}: {device.hold}\nВы вручную сверили ПЛУ и план? Расписания с этими весами будут отключены до повторной проверки."
            ):
                with operation_lock("exchange"):
                    self.store.resolve(address, parse_settings(self.storage.read()))

    def _reload(self, key: str | None) -> None:
        self.state = self.store.read()
        self.status.setText(_summary(self.state))
        self.cashier.setChecked(self.state.cashier)
        self.rules.clear()
        for ident, rule in self.state.rules.items():
            self.rules.addItem(f"{rule.spec.name} · {PHASE[rule.phase]}", ident)
        self.rules.setCurrentIndex(max(0, self.rules.findData(key)))
        self._show_rule()
        details = []
        for address, device in self.store.devices().items():
            checked = local_time(device.checked) if device.checked else "—"
            synced = local_time(device.synced) if device.synced else "—"
            details.append(
                f"{address}: {device.hold or device.message}\nПроверка: {checked} · Выгрузка: {synced}"
                f" · Проверок без изменений подряд: {device.unchanged}"
            )
        self.log.setPlainText("\n".join(details + self.state.notices))


class AutomationStatus(QWidget):
    def __init__(self, storage: SettingsStore):
        super().__init__()
        self.on_exchange_page = True
        self.store = AutomationStore(storage.path.parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(22, 4, 22, 4)
        self.text = label("")
        row.addWidget(self.text, 1)
        self.pause = QPushButton("Пауза 30 мин")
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
            if any(d.hold for d in devices.values()):
                text += " Требуется сверка ПЛУ."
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
