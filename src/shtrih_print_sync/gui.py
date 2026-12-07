"""Единое окно кассира и администратора."""

import os
import sqlite3
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from importlib.resources import files
from queue import Empty, SimpleQueue

from filelock import Timeout
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .admin import SettingsPage
from .config import Scale, Settings, parse_settings
from .jobs import Action, Outcome, data_dir, describe_error, operation_lock, run_scales
from .local import History, LocalSettings

TITLE = "Выгрузка в весы ШТРИХ-ПРИНТ"


def local_time(value: str) -> str:
    return datetime.fromisoformat(value).astimezone().strftime("%d.%m.%Y %H:%M")


def journal_target(key: str, scale: Scale) -> str:
    return f"{key}@{scale.host}:{scale.port}"


def label(text: str, role: str = "") -> QLabel:
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setObjectName(role)
    return widget


def button(text: str, role: str) -> QPushButton:
    widget = QPushButton(text)
    widget.setObjectName(role)
    return widget


def page_layout(widget: QWidget, title: str, description: str) -> QVBoxLayout:
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(26, 22, 26, 22)
    layout.setSpacing(14)
    layout.addWidget(label(title, "pageTitle"))
    layout.addWidget(label(description, "subtitle"))
    return layout


def table(columns: list[str], stretch_column: int) -> QTableWidget:
    widget = QTableWidget(0, len(columns))
    widget.setHorizontalHeaderLabels(columns)
    widget.verticalHeader().hide()
    widget.verticalHeader().setDefaultSectionSize(38)
    widget.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    widget.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    widget.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    widget.setAlternatingRowColors(True)
    widget.horizontalHeader().setMinimumSectionSize(96)
    widget.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    widget.horizontalHeader().setSectionResizeMode(
        stretch_column, QHeaderView.ResizeMode.Stretch
    )
    return widget


class ExchangePage(QWidget):
    busy_changed = Signal(bool)

    def __init__(self, storage: LocalSettings, history: History):
        super().__init__()
        self.storage = storage
        self.history = history
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.settings: Settings | None = None
        self.last_success = history.last_successes()
        self.retry_keys: list[str] = []
        self.active_keys: list[str] = []
        self.rows: dict[str, int] = {}
        self.outcomes: dict[str, Outcome] = {}
        self.events: SimpleQueue[str | Outcome] = SimpleQueue()
        self.job: Future[None] | None = None
        self.action: Action = "sync"
        self.history_failed = False

        layout = page_layout(self, "Выгрузка", "Весовые товары из 1С:УНФ → ШТРИХ-ПРИНТ")
        controls = QHBoxLayout()
        controls.setSpacing(8)
        self.upload_button = button("Выгрузить на все весы", "primaryButton")
        self.upload_button.clicked.connect(lambda: self.start("sync"))
        self.retry_button = button("Повторить неудачные", "secondaryButton")
        self.retry_button.setToolTip("Повторить выгрузку только на весах с ошибками")
        self.retry_button.clicked.connect(lambda: self.start("sync", retry=True))
        self.check_button = button("Проверить связь", "secondaryButton")
        self.check_button.clicked.connect(lambda: self.start("check"))
        for control in (self.upload_button, self.retry_button, self.check_button):
            controls.addWidget(control)
        controls.addStretch()
        layout.addLayout(controls)

        self.scales = table(["Весы", "Результат", "Последняя выгрузка"], 1)
        self.scales.setColumnWidth(0, 170)
        self.scales.setColumnWidth(2, 155)
        self.scales.itemSelectionChanged.connect(self.show_details)
        layout.addWidget(self.scales, 1)

        self.details = label("", "detail")
        self.details.hide()
        layout.addWidget(self.details)
        self.status = label("", "status")
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(5)
        self.progress.hide()
        layout.addWidget(self.progress)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.collect_results)
        self.reload_settings()

    def reload_settings(self) -> None:
        self.scales.setRowCount(0)
        self.details.hide()
        self.rows.clear()
        self.outcomes.clear()
        self.retry_keys.clear()
        self.settings = None
        if not self.storage.path.exists():
            self.status.setText(
                "Первый запуск. Добавьте источник 1С и весы в настройках."
            )
        else:
            try:
                self.settings = parse_settings(self.storage.read())
            except (OSError, ValueError) as error:
                self.status.setText(f"Настройки не загружены: {describe_error(error)}")
            else:
                for key, scale in self.settings.scales.items():
                    row = self.scales.rowCount()
                    self.rows[key] = row
                    self.scales.insertRow(row)
                    last = self.last_success.get(journal_target(key, scale))
                    for column, text in enumerate(
                        (
                            scale.name,
                            "Готово к работе",
                            local_time(last) if last else "—",
                        )
                    ):
                        self.scales.setItem(row, column, QTableWidgetItem(text))
                self.status.setText(
                    f"Включено устройств: {len(self.rows)}."
                    if self.rows
                    else "Нет включённых весов."
                )
        self.update_buttons()

    def update_buttons(self) -> None:
        ready = self.job is None and bool(self.rows)
        self.upload_button.setEnabled(ready)
        self.check_button.setEnabled(ready)
        self.retry_button.setEnabled(ready and bool(self.retry_keys))

    def start(self, action: Action, *, retry: bool = False) -> None:
        settings = self.settings
        if settings is None or self.job is not None:
            return
        keys = self.retry_keys.copy() if retry else list(self.rows)
        if not keys:
            return
        if action == "sync":
            self.retry_keys.clear()
        self.action = action
        self.active_keys = keys
        self.history_failed = False
        self.scales.clearSelection()
        self.details.hide()
        for key in keys:
            self.outcomes.pop(key, None)
            self.set_result(key, "Ожидание")
        self.status.setText("Подготовка…")
        self.progress.show()
        self.job = self.executor.submit(
            run_scales,
            settings,
            keys,
            action,
            self.storage.get_secret,
            self.events.put,
            self.events.put,
        )
        self.update_buttons()
        self.busy_changed.emit(True)
        self.timer.start(80)

    def collect_results(self) -> None:
        job = self.job
        if job is None:
            return
        finished = job.done()
        while True:
            try:
                event = self.events.get_nowait()
            except Empty:
                break
            if isinstance(event, str):
                self.status.setText(event)
            else:
                self.show_outcome(event)
        if not finished:
            return
        self.timer.stop()
        self.progress.hide()
        self.job = None
        try:
            job.result()
        except Timeout:
            self.mark_unfinished()
            self.status.setText("Другая выгрузка или проверка весов уже выполняется.")
        except Exception:
            self.mark_unfinished()
            self.status.setText("Операция прервана. Обратитесь к администратору.")
        else:
            ok = sum(self.outcomes[key].ok for key in self.active_keys)
            verb = "Выгрузка" if self.action == "sync" else "Проверка связи"
            journal = " Журнал недоступен." if self.history_failed else ""
            self.status.setText(
                f"{verb}: успешно на {ok} из {len(self.active_keys)} устройств.{journal}"
            )
        self.update_buttons()
        self.busy_changed.emit(False)

    def mark_unfinished(self) -> None:
        for key in self.active_keys:
            if key not in self.outcomes:
                self.set_result(key, "Не выполнено", "#a12a26")
                if self.action == "sync":
                    self.retry_keys.append(key)

    def set_result(self, key: str, message: str, color: str = "#526176") -> None:
        item = QTableWidgetItem(message)
        item.setToolTip(message)
        item.setForeground(QColor(color))
        self.scales.setItem(self.rows[key], 1, item)

    def show_outcome(self, outcome: Outcome) -> None:
        assert self.settings is not None
        key = outcome.key
        target = journal_target(key, self.settings.scales[key])
        self.outcomes[key] = outcome
        if self.action == "sync":
            if outcome.ok:
                now = datetime.now(UTC).isoformat(timespec="seconds")
                self.last_success[target] = now
                self.scales.setItem(
                    self.rows[key], 2, QTableWidgetItem(local_time(now))
                )
            else:
                self.retry_keys.append(key)
        if outcome.ok:
            self.set_result(key, outcome.message, "#167047")
        else:
            self.set_result(key, f"Ошибка · {outcome.message}", "#a12a26")
            if not self.scales.selectedItems():
                self.scales.selectRow(self.rows[key])
        self.show_details()
        try:
            self.history.record(self.action, outcome, target)
        except sqlite3.Error:
            self.history_failed = True

    def show_details(self) -> None:
        selected = self.scales.selectedItems()
        outcome = next(
            (
                self.outcomes.get(key)
                for key, row in self.rows.items()
                if selected and row == selected[0].row()
            ),
            None,
        )
        self.details.setText(f"{outcome.name}: {outcome.message}" if outcome else "")
        self.details.setVisible(outcome is not None)


class JournalPage(QWidget):
    def __init__(self, history: History):
        super().__init__()
        self.history = history
        layout = page_layout(self, "Журнал", "Последние выгрузки и проверки связи")
        body = QSplitter(Qt.Orientation.Horizontal)
        self.entries = table(["Дата", "Весы", "Операция", "Итог"], 1)
        self.entries.setColumnWidth(0, 133)
        self.entries.setColumnWidth(2, 95)
        self.entries.setColumnWidth(3, 92)
        self.entries.itemSelectionChanged.connect(self.show_entry)
        body.addWidget(self.entries)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setMinimumWidth(140)
        body.addWidget(self.details)
        body.setStretchFactor(0, 3)
        body.setStretchFactor(1, 2)
        body.setCollapsible(0, False)
        body.setCollapsible(1, False)
        layout.addWidget(body, 1)

    def reload(self) -> None:
        self.entries.setRowCount(0)
        try:
            rows = self.history.recent()
        except sqlite3.Error:
            self.details.setPlainText("Не удалось прочитать журнал.")
            return
        for date, name, action, ok, result in rows:
            row = self.entries.rowCount()
            self.entries.insertRow(row)
            verb = "Выгрузка" if action == "sync" else "Проверка"
            status = "Успешно" if ok else "Ошибка"
            for column, text in enumerate((local_time(date), name, verb)):
                self.entries.setItem(row, column, QTableWidgetItem(text))
            entry = QTableWidgetItem(status)
            entry.setData(
                Qt.ItemDataRole.UserRole,
                f"{name} · {verb}\n{local_time(date)}\n\n{result}",
            )
            entry.setForeground(QColor("#167047" if ok else "#a12a26"))
            self.entries.setItem(row, 3, entry)
        if rows:
            self.entries.selectRow(0)
        else:
            self.details.setPlainText("Операций пока нет.")

    def show_entry(self) -> None:
        selected = self.entries.selectedItems()
        entry = self.entries.item(selected[0].row(), 3) if selected else None
        self.details.setPlainText(entry.data(Qt.ItemDataRole.UserRole) if entry else "")


class OperatorWindow(QMainWindow):
    def __init__(self, storage: LocalSettings, history: History):
        super().__init__()
        self.setWindowTitle(TITLE)
        self.setMinimumSize(780, 460)
        screen = self.screen().availableGeometry()
        self.resize(min(1080, screen.width() - 48), min(680, screen.height() - 48))
        root = QWidget()
        self.setCentralWidget(root)
        shell = QHBoxLayout(root)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(166)
        navigation = QVBoxLayout(sidebar)
        navigation.setContentsMargins(14, 21, 14, 18)
        navigation.setSpacing(7)
        navigation.addWidget(label("ШТРИХ-ПРИНТ", "brand"))
        navigation.addWidget(label("Синхронизация", "subtitle"))
        navigation.addSpacing(15)

        self.pages = QStackedWidget()
        self.exchange = ExchangePage(storage, history)
        self.journal = JournalPage(history)
        self.settings = SettingsPage(storage)
        self.navigation = QButtonGroup(self)
        self.nav_buttons: list[QPushButton] = []
        for text, page in (
            ("Выгрузка", self.exchange),
            ("Журнал", self.journal),
            ("Настройки", self.settings),
        ):
            index = self.pages.addWidget(page)
            item = button(text, "navButton")
            item.setCheckable(True)
            self.navigation.addButton(item, index)
            self.nav_buttons.append(item)
            navigation.addWidget(item)
        self.navigation.idClicked.connect(self.navigate)
        self.nav_buttons[0].setChecked(True)
        navigation.addStretch()
        navigation.addWidget(label("1С:Фреш  /  Весы", "subtitle"))
        shell.addWidget(sidebar)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        content_layout.addWidget(self.pages, 1)
        self.close_notice = QFrame()
        self.close_notice.setObjectName("panel")
        notice_layout = QHBoxLayout(self.close_notice)
        self.close_message = label("")
        notice_layout.addWidget(self.close_message, 1)
        self.close_discard = button("Закрыть без сохранения", "dangerButton")
        self.close_discard.clicked.connect(self.discard_and_close)
        notice_layout.addWidget(self.close_discard)
        cancel = button("Отмена", "secondaryButton")
        cancel.clicked.connect(self.close_notice.hide)
        notice_layout.addWidget(cancel)
        notice_wrapper = QVBoxLayout()
        notice_wrapper.setContentsMargins(26, 0, 26, 15)
        notice_wrapper.addWidget(self.close_notice)
        content_layout.addLayout(notice_wrapper)
        self.close_notice.hide()
        shell.addWidget(content, 1)

        self.settings.saved.connect(self.close_notice.hide)
        self.settings.saved.connect(self.exchange.reload_settings)
        self.settings.busy_changed.connect(self.settings_busy_changed)
        self.exchange.busy_changed.connect(self.exchange_busy_changed)
        self.settings_busy = False
        self.discard_confirmed = False

    def navigate(self, index: int) -> None:
        if self.pages.currentIndex() == index:
            return
        self.close_notice.hide()
        if self.pages.currentWidget() is self.settings:
            self.settings.leave()
        self.pages.setCurrentIndex(index)
        if index == 1:
            self.journal.reload()
        if index == 2:
            self.settings.open()

    def settings_busy_changed(self, busy: bool) -> None:
        self.settings_busy = busy
        self.close_notice.hide()
        self.nav_buttons[0].setEnabled(not busy)
        self.nav_buttons[1].setEnabled(not busy)

    def exchange_busy_changed(self, busy: bool) -> None:
        self.close_notice.hide()
        self.nav_buttons[2].setEnabled(not busy)
        if not busy and self.pages.currentWidget() is self.journal:
            self.journal.reload()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.exchange.job is not None or self.settings_busy:
            self.close_message.setText("Дождитесь окончания операции.")
            self.close_discard.hide()
        elif self.settings.dirty and not self.discard_confirmed:
            self.close_message.setText("В настройках есть несохранённые изменения.")
            self.close_discard.show()
        else:
            self.exchange.executor.shutdown(wait=False)
            self.settings.close()
            super().closeEvent(event)
            return
        self.close_notice.show()
        event.ignore()

    def discard_and_close(self) -> None:
        self.discard_confirmed = True
        if not self.close():
            self.discard_confirmed = False


def initialize_style(app: QApplication) -> None:
    app.setStyle("Fusion")
    app.setFont(QFont("Segoe UI", 10))
    app.setStyleSheet(
        files("shtrih_print_sync").joinpath("theme.qss").read_text(encoding="utf-8")
    )


def startup_error(app: QApplication, message: str) -> int:
    window = QMainWindow()
    window.setWindowTitle(TITLE)
    body = QWidget()
    window.setCentralWidget(body)
    page_layout(body, TITLE, message)
    window.show()
    app.exec()
    return 1


def main() -> int:
    if os.name != "nt":
        return 1
    app = QApplication(sys.argv)
    app.setApplicationName(TITLE)
    initialize_style(app)
    try:
        with operation_lock("application"):
            directory = data_dir()
            window = OperatorWindow(
                LocalSettings(directory), History(directory / "history.sqlite3")
            )
            window.show()
            return app.exec()
    except Timeout:
        return startup_error(app, "Программа уже открыта.")
    except (OSError, sqlite3.Error):
        return startup_error(app, "Не удалось открыть локальные данные приложения.")
