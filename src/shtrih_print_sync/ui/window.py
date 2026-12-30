"""Навигация, фокус и закрытие окна оператора."""

from PySide6.QtGui import (
    QCloseEvent,
    QKeySequence,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QMainWindow,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..application.updates import InstallConditions
from ..infrastructure.storage.history import History
from ..infrastructure.storage.local import LocalSettings
from ..infrastructure.updates.releases import installed_version
from .exchange import ExchangePage
from .help_page import HelpPage
from .journal import JournalPage
from .settings.automation import AutomationStatus
from .settings.page import SettingsPage
from .update_controller import UpdateController
from .widgets.icons import app_icon, icon_button
from .widgets.operator import label
from .widgets.step import Step

TITLE = "Выгрузка в весы ШТРИХ-ПРИНТ"


class OperatorWindow(QMainWindow):
    def __init__(self, storage: LocalSettings, history: History | None):
        super().__init__()
        self.setWindowTitle(TITLE)
        self.setWindowIcon(app_icon())
        self.setMinimumSize(660, 360)
        screen = self.screen().availableGeometry()
        self.resize(min(1080, screen.width() - 48), min(680, screen.height() - 48))
        root = QWidget()
        self.setCentralWidget(root)
        shell = QHBoxLayout(root)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(144)
        navigation = QVBoxLayout(sidebar)
        navigation.setContentsMargins(14, 21, 14, 18)
        navigation.setSpacing(7)
        navigation.addWidget(label("ШТРИХ-ПРИНТ", "brand"))
        navigation.addWidget(label("Синхронизация", "subtitle"))
        navigation.addSpacing(15)

        self.pages = QStackedWidget()
        self.exchange = ExchangePage(storage, history)
        self.journal = JournalPage(history)
        self.journal.search.setAccessibleName("Поиск по журналу")
        self.journal.entries.setAccessibleName("Запуски в журнале")
        self.journal.status_filter.setAccessibleName("Фильтр по итогу запуска")
        self.journal.operation_filter.setAccessibleName("Фильтр по операции")
        self.journal.details.setAccessibleName(
            "Результаты и повторы выбранного запуска"
        )
        self.settings = SettingsPage(storage)
        self._version = installed_version()
        self.help_page = HelpPage(self._version)
        self.navigation = QButtonGroup(self)
        self.nav_buttons: list[QPushButton] = []
        for text, glyph, page in (
            ("Выгрузка", "export", self.exchange),
            ("Журнал", "journal", self.journal),
            ("Настройки", "settings", self.settings),
            ("Справка", "view", self.help_page),
        ):
            index = self.pages.addWidget(page)
            item = icon_button(text, glyph, "navButton")
            item.setCheckable(True)
            self.navigation.addButton(item, index)
            self.nav_buttons.append(item)
            navigation.addWidget(item)
        self.navigation.idClicked.connect(self.navigate)
        self.nav_buttons[0].setChecked(True)
        for index, key in ((0, "Ctrl+1"), (1, "Ctrl+2"), (3, "F1")):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(self.nav_buttons[index].click)
            self.nav_buttons[index].setToolTip(
                f"{self.nav_buttons[index].text()} ({key})"
            )
        navigation.addStretch()
        navigation.addWidget(label("1С  /  Весы", "subtitle"))
        shell.addWidget(sidebar)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        self.updates = UpdateController(
            self,
            self.settings,
            storage.path.parent,
            self._version,
            self.install_conditions,
            self.pages,
        )
        content_layout.addLayout(self.updates.layout)
        self.automation = AutomationStatus(storage)
        content_layout.addWidget(self.automation)
        content_layout.addWidget(self.updates.reports, 1)
        self.close_notice = QFrame()
        self.close_notice.setObjectName("panel")
        notice_layout = QHBoxLayout(self.close_notice)
        self.close_message = label("")
        notice_layout.addWidget(self.close_message, 1)
        self.close_discard = icon_button(
            "Закрыть без сохранения", "close", "dangerButton"
        )
        self.close_discard.clicked.connect(self.discard_and_close)
        notice_layout.addWidget(self.close_discard)
        cancel = icon_button("Отмена", "back", "secondaryButton")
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
        self.exchange.settings_requested.connect(self.open_settings_section)
        self.exchange.journal_requested.connect(self.open_journal_run)
        self.settings_busy = False
        self.discard_confirmed = False

    def install_conditions(self) -> InstallConditions:
        return InstallConditions(
            exchanging=self.exchange.job is not None,
            awaiting_confirmation=bool(self.exchange.session.prepared_keys),
            settings_busy=self.settings_busy,
            collecting_report=self.journal.report_busy,
            dirty=self.settings.dirty,
            dialog_open=(
                QApplication.activeModalWidget() is not None
                or isinstance(self.settings.steps.currentWidget(), Step)
                or self.settings.automation.pending is not None
                or bool(self.updates.reports.currentIndex())
                or self.exchange.reports.report.isVisible()
                or self.help_page.reports.report.isVisible()
            ),
            retry=self.exchange.pending_retry(),
            settings_open=self.pages.currentWidget() is self.settings,
        )

    def navigate(self, index: int) -> None:
        if (
            not 0 <= index < len(self.nav_buttons)
            or not self.nav_buttons[index].isEnabled()
        ):
            return
        self.updates.reports.return_to_list()
        if self.pages.currentIndex() == index:
            self._focus_section(index)
            return
        self.close_notice.hide()
        if self.pages.currentWidget() is self.settings:
            self.settings.leave()
        self.pages.setCurrentIndex(index)
        self.automation.on_exchange_page = index == 0
        self.automation.refresh()
        self.nav_buttons[index].setChecked(True)
        if index == 1:
            self.journal.reload()
        if index == 2:
            self.settings.open()
        self._focus_section(index)
        self.updates.refresh()

    def _focus_section(self, index: int) -> None:
        if index == 0:
            if self.exchange.scales.isVisible():
                if self.exchange.scales.currentRow() < 0:
                    self.exchange.scales.setCurrentCell(0, 0)
                self.exchange.scales.setFocus()
            else:
                self.exchange.settings_button.setFocus()
        elif index == 1:
            self.journal.search.setFocus()
        elif index == 3:
            self.help_page.scroll_area.setFocus()

    def open_journal_run(self, key: str):
        self.navigate(1)
        if self.pages.currentWidget() is self.journal:
            self.journal.open_run(key)

    def open_settings_section(self, section: str) -> None:
        self.navigate(2)
        if self.pages.currentWidget() is self.settings:
            self.settings.open_section(section)

    def settings_busy_changed(self, busy: bool) -> None:
        self.settings_busy = busy
        self.close_notice.hide()
        self.nav_buttons[0].setEnabled(not busy)
        self.nav_buttons[1].setEnabled(not busy)
        self.nav_buttons[3].setEnabled(not busy)
        self.updates.refresh()

    def exchange_busy_changed(self, busy: bool) -> None:
        self.close_notice.hide()
        self.nav_buttons[2].setEnabled(not busy)
        self.updates.refresh()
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
            self.updates.shutdown()
            self.journal.close()
            self.settings.close()
            super().closeEvent(event)
            return
        self.close_notice.show()
        event.ignore()

    def discard_and_close(self) -> None:
        self.discard_confirmed = True
        if not self.close():
            self.discard_confirmed = False
