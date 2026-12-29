"""Настройки источника, профилей и весов внутри главного окна."""

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QSpinBox,
)

from ...infrastructure.diagnostics.settings import (
    LOG_LEVELS,
    MAX_LOG_MIB,
    MIN_LOG_MIB,
    LogSettings,
    load_log_settings,
    save_log_settings,
)
from ...infrastructure.jobs import describe_error
from ...infrastructure.updates.preferences import (
    UpdatePreferences,
    load_update_preferences,
    save_update_preferences,
)
from ..widgets.icons import icon_button
from .forms import FormTools


class Maintenance(QObject, FormTools):
    update_requested = Signal()
    release_requested = Signal()
    release_notes_requested = Signal()
    install_requested = Signal()
    update_preferences_saved = Signal()
    diagnostics_saved = Signal()

    def __init__(
        self,
        *,
        set_error: Callable[[QLabel, str], None],
        update_actions_enabled: Callable[[], None],
        mark_form_edited: Callable[[str], None],
        edited_forms: set[str],
        directory: Path,
        status: QLabel,
    ) -> None:
        super().__init__()
        self._last_report = ""
        self._auto_install_available = False
        self.set_error = set_error
        self.update_actions_enabled = update_actions_enabled
        self.mark_form_edited = mark_form_edited
        self.edited_forms = edited_forms
        self.directory = directory
        self.status = status

    def _build_updates_panel(self) -> QFrame:
        panel, layout = self._panel("Обновления программы")
        self._installed_version = QLabel()
        layout.addWidget(self._installed_version)
        hint = QLabel(
            "Фоновая проверка ищет новые версии на GitHub. Установленная программа "
            "может обновиться и перезапуститься сама: по кнопке или автоматически, "
            "если включить эту настройку. Для портативной версии доступна страница релиза."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self._update_status = QLabel()
        self._update_status.setWordWrap(True)
        layout.addWidget(self._update_status)
        self._update_wait = QLabel()
        self._update_wait.setWordWrap(True)
        self._update_wait.setObjectName("subtitle")
        self._update_wait.hide()
        layout.addWidget(self._update_wait)
        self._update_progress = QProgressBar()
        self._update_progress.setRange(0, 100)
        self._update_progress.setTextVisible(False)
        self._update_progress.setFixedHeight(5)
        self._update_progress.hide()
        layout.addWidget(self._update_progress)

        self._background_updates = QCheckBox("Проверять обновления в фоне")
        self._background_updates.setToolTip(
            "Проверять выпуски при запуске программы и периодически."
        )
        self._background_updates.toggled.connect(self._background_updates_toggled)
        layout.addWidget(self._background_updates)

        self._auto_install = QCheckBox("Устанавливать обновления автоматически")
        self._auto_install.setToolTip(
            "Доступно только для установленной версии программы и при включённой "
            "фоновой проверке обновлений."
        )
        self._auto_install.toggled.connect(self._update_preferences_edited)
        layout.addWidget(self._auto_install)

        self._updates_error = self._error_label()
        layout.addWidget(self._updates_error)

        preferences_row = QHBoxLayout()
        preferences_row.addStretch(1)
        self._updates_save = icon_button("Сохранить", "save", "primaryButton")
        self._updates_save.clicked.connect(self._save_update_preferences)
        preferences_row.addWidget(self._updates_save)
        layout.addLayout(preferences_row)

        row = QHBoxLayout()
        self._check_update = icon_button("Проверить обновления", "refresh")
        self._check_update.clicked.connect(self.update_requested.emit)
        row.addWidget(self._check_update)
        self._install_update = icon_button("Установить и перезапустить", "export")
        self._install_update.clicked.connect(self.install_requested.emit)
        self._install_update.hide()
        row.addWidget(self._install_update)
        row.addStretch()
        layout.addLayout(row)

        row = QHBoxLayout()
        self._open_release = icon_button("Открыть страницу релизов", "external")
        self._open_release.clicked.connect(self.release_requested.emit)
        row.addWidget(self._open_release)
        self._update_diagnostics = ""
        self._copy_update_diagnostics = icon_button("Скопировать диагностику", "copy")
        self._copy_update_diagnostics.setEnabled(False)
        self._copy_update_diagnostics.clicked.connect(
            lambda: QApplication.clipboard().setText(self._update_diagnostics)
        )
        row.addWidget(self._copy_update_diagnostics)
        row.addStretch()
        layout.addLayout(row)
        self._release_notes = icon_button("Что нового…", "view")
        self._release_notes.clicked.connect(self.release_notes_requested.emit)
        self._release_notes.hide()
        layout.addWidget(self._release_notes)
        return panel

    def set_installed_version(self, version: str | None) -> None:
        self._installed_version.setText(f"Текущая версия: {version or 'не определена'}")

    def set_update_status(
        self, message: str, *, checking: bool = False, percent: int | None = None
    ) -> None:
        if self._update_status.text() != message:
            self._update_status.setText(message)
        if percent is not None:
            self._update_progress.setValue(percent)
        self._update_progress.setVisible(percent is not None)
        self._check_update.setEnabled(not checking)

    def set_update_diagnostics(self, report: str) -> None:
        self._update_diagnostics = report
        self._copy_update_diagnostics.setEnabled(bool(report))

    def set_update_install(self, available: bool, enabled: bool) -> None:
        self._install_update.setVisible(available)
        self._install_update.setEnabled(available and enabled)

    def set_update_context(self, message: str, *, notes_available: bool) -> None:
        self._update_wait.setText(message)
        self._update_wait.setVisible(bool(message))
        self._release_notes.setVisible(notes_available)

    def set_can_auto_install(self, available: bool) -> None:
        self._auto_install_available = bool(available)
        self.update_actions_enabled()

    def _load_update_preferences(self) -> None:
        preferences = load_update_preferences(self.directory)
        self._background_updates.setChecked(preferences.background)
        self._auto_install.setChecked(
            preferences.auto_install and preferences.background
        )
        self.edited_forms.discard("updates")
        self.set_error(self._updates_error, "")
        self.update_actions_enabled()

    def _background_updates_toggled(self, checked: bool) -> None:
        if not checked:
            self._auto_install.setChecked(False)
        self.mark_form_edited("updates")
        self.update_actions_enabled()

    def _update_preferences_edited(self, _checked: bool = False) -> None:
        self.mark_form_edited("updates")
        self.update_actions_enabled()

    def _save_update_preferences(self) -> None:
        background = self._background_updates.isChecked()
        preferences = UpdatePreferences(
            background=background,
            auto_install=background and self._auto_install.isChecked(),
        )
        try:
            save_update_preferences(self.directory, preferences)
        except (OSError, ValueError) as error:
            self.set_error(self._updates_error, describe_error(error))
            return
        if not background:
            self._auto_install.setChecked(False)
        self.edited_forms.discard("updates")
        self.set_error(self._updates_error, "")
        self.status.setText("Настройки обновлений сохранены.")
        self.update_actions_enabled()
        self.update_preferences_saved.emit()

    def _build_diagnostics_panel(self) -> QFrame:
        panel, layout = self._panel("Технические журналы")
        hint = QLabel(
            "Здесь настраиваются технические журналы. Изменения действуют "
            "со следующей операции; сводки в журнале кассира сохраняются "
            "при любом уровне. Проверка конкретного устройства: "
            "«Весы → Диагностика связи…»."
        )
        hint.setObjectName("subtitle")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        form = self._form()
        self._log_level = QComboBox()
        for level in LOG_LEVELS:
            self._log_level.addItem(level, level)
        self._log_level.setToolTip(
            "DEBUG — самые подробные технические записи, INFO — основные "
            "события, WARNING — предупреждения и ошибки, ERROR — только ошибки."
        )
        self._describe_combo(self._log_level, "Уровень технических журналов")
        self._log_level.currentIndexChanged.connect(
            lambda _index: self.mark_form_edited("diagnostics")
        )
        form.addRow("Уровень технических журналов", self._log_level)

        self._log_limit = QSpinBox()
        self._log_limit.setRange(MIN_LOG_MIB, MAX_LOG_MIB)
        self._log_limit.setSuffix(" МиБ")
        self._log_limit.setValue(LogSettings().max_mib)
        self._log_limit.setToolTip(
            "Общий предельный размер технических журналов. При превышении "
            "старые записи удаляются."
        )
        self._log_limit.valueChanged.connect(
            lambda _value: self.mark_form_edited("diagnostics")
        )
        form.addRow("Предельный размер журналов", self._log_limit)
        layout.addLayout(form)

        self._diagnostics_error = self._error_label()
        layout.addWidget(self._diagnostics_error)

        row = QHBoxLayout()
        row.addStretch(1)
        self._diagnostics_save = icon_button(
            "Сохранить настройки журналов", "save", "primaryButton"
        )
        self._diagnostics_save.clicked.connect(self._save_diagnostics)
        row.addWidget(self._diagnostics_save)
        layout.addLayout(row)

        self._report_button = icon_button(
            "Скопировать последний отчёт настроек", "copy"
        )
        self._report_button.setEnabled(False)
        self._report_button.clicked.connect(self._copy_last_report)
        layout.addWidget(self._report_button)
        return panel

    def _load_diagnostics(self) -> None:
        settings = load_log_settings(self.directory)
        self._log_level.setCurrentIndex(self._log_level.findData(settings.level))
        self._log_limit.setValue(settings.max_mib)
        self.set_error(self._diagnostics_error, "")
        self.edited_forms.discard("diagnostics")

    def _save_diagnostics(self) -> None:
        level = self._log_level.currentData()
        if level not in LOG_LEVELS:
            self.set_error(self._diagnostics_error, "Выберите уровень журналов.")
            return
        try:
            settings = LogSettings(level=level, max_mib=self._log_limit.value())
            save_log_settings(self.directory, settings)
        except (OSError, ValueError) as error:
            self.set_error(self._diagnostics_error, describe_error(error))
            return
        self.set_error(self._diagnostics_error, "")
        self.edited_forms.discard("diagnostics")
        self.status.setText("Настройки диагностики сохранены.")
        self.update_actions_enabled()
        self.diagnostics_saved.emit()

    def _copy_last_report(self) -> None:
        if self._last_report:
            QApplication.clipboard().setText(self._last_report)
