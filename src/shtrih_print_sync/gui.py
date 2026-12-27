"""Единое окно кассира и администратора."""

import asyncio
import os
import sqlite3
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event
from time import monotonic, time
from typing import Any
from uuid import uuid4

from filelock import Timeout
from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAccessible,
    QAccessibleAnnouncementEvent,
    QCloseEvent,
    QColor,
    QDesktopServices,
    QFont,
    QKeySequence,
    QPainter,
    QPen,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QProxyStyle,
    QPushButton,
    QStackedWidget,
    QStyle,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .admin import SettingsPage
from .application.results import (
    Action,
    HistoryAction,
    Outcome,
    OutcomeStatus,
    PreparationError,
    PreparationResult,
    ScaleProgress,
    catalog_status,
)
from .catalog import CatalogResult
from .config import Scale, Settings, normalize_mappings, parse_settings
from .diagnostics import Trace
from .help_page import HelpPage
from .icons import app_icon, glyph_icon, icon_button
from .jobs import (
    data_dir,
    describe_error,
    operation_lock,
    prepare_upload,
    profile_source_title,
    profile_title,
    run_scales,
    unexpected_error,
)
from .journal import JournalPage
from .local import History, LocalSettings
from .operator_widgets import (
    ERROR_COLOR,
    OK_COLOR,
    PARTIAL_COLOR,
    RESULT_COLOR,
    first_line,
    label,
    local_time,
    page_layout,
    table,
)
from .presentation.formatting import catalog_notes, warning_lines
from .update_package import (
    UpdateProgress,
    cleanup_old_installers,
    download_update,
    verify_downloaded_update,
)
from .update_preferences import load_update_preferences
from .updates import (
    LATEST_RELEASE_URL,
    VERSION,
    CachedReleaseCheck,
    ReleaseCheck,
    Update,
    UpdateCheckError,
    check_for_update,
    installed_version,
    load_cached_check,
    read_release_notes,
    save_cached_check,
)
from .windows_updates import (
    LAUNCH_ERROR,
    check_update_handoff,
    installer_target,
    launch_installer,
    save_update_handoff,
)

TITLE = "Выгрузка в весы ШТРИХ-ПРИНТ"
UPDATE_CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000
AUTO_INSTALL_GRACE_SECONDS = 30
PREPARED_MAX_AGE_SECONDS = 10 * 60

# Цветовая палитра по кругу Иттен: основной — приглушённая сосна-бирюза,
# дополняющий — глина/терракота, ошибка — тёплая глина.
PRIMARY_COLOR = QColor("#457B6D")
PRIMARY_DARK = QColor("#2E534B")
WHITE = QColor("#FFFFFF")


class CheckBoxStyle(QProxyStyle):
    """Рисует чекбокс с видимой галочкой в цвете бренда вместо синего."""

    def drawPrimitive(self, element, option, painter, widget=None):
        if element != QStyle.PrimitiveElement.PE_IndicatorCheckBox:
            super().drawPrimitive(element, option, painter, widget)
            return
        enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
        rect = option.rect.adjusted(1, 1, -1, -1)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if option.state & QStyle.StateFlag.State_On:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(PRIMARY_COLOR)
            painter.drawRoundedRect(rect, 4, 4)
            inner = rect.adjusted(4, 4, -4, -4)
            pen = QPen(WHITE, 2.2)
            painter.setPen(pen)
            cx = inner.center()
            painter.drawLine(inner.left(), cx.y(), cx.x(), inner.bottom())
            painter.drawLine(cx.x(), inner.bottom(), inner.right(), inner.top())
        else:
            frame = PRIMARY_COLOR if enabled else QColor("#A89C8E")
            pen = QPen(frame, 1.6 if enabled else 1.2)
            painter.setPen(pen)
            painter.setBrush(WHITE)
            painter.drawRoundedRect(rect, 4, 4)
        painter.restore()


def _package_dir() -> Path:
    """Каталог пакета: в режиме разработки — исходный, в собранном exe — _MEIPASS."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass) / "shtrih_print_sync"
    return Path(__file__).resolve().parent


def journal_target(key: str, scale: Scale) -> str:
    return f"{key}@{scale.host}:{scale.port}"


def announce(widget: QWidget, message: str) -> None:
    if QAccessible.isActive():
        QAccessible.updateAccessibility(QAccessibleAnnouncementEvent(widget, message))


class ExchangePage(QWidget):
    busy_changed = Signal(bool)
    settings_requested = Signal(str)

    def __init__(self, storage: LocalSettings, history: History | None):
        super().__init__()
        self.storage = storage
        self.history = history
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.settings: Settings | None = None
        try:
            self.last_success = history.last_successes() if history is not None else {}
        except sqlite3.Error:
            self.last_success = {}
        self.prepared: dict[str, PreparationResult] | None = None
        self.prepared_keys: list[str] = []
        self.prepared_results: dict[str, PreparationResult] = {}
        self.snapshot_keys: list[str] = []
        self.snapshot_read_at: datetime | None = None
        self.snapshot_deadline = 0.0
        self.retry_keys: list[str] = []
        self.active_keys: list[str] = []
        self.rows: dict[str, int] = {}
        self.outcomes: dict[str, Outcome] = {}
        self.details_text: dict[str, str] = {}
        self.events: SimpleQueue[str | ScaleProgress | Outcome] = SimpleQueue()
        self.job: Future[Any] | None = None
        self.upload_stop: Event | None = None
        self.job_action = ""
        self.action: Action = "sync"
        self.history_failed = False
        self.upload_run_id: str | None = None
        self.check_run_id: str | None = None
        self.upload_attempt = 0
        self.loading = False
        self.updating = False
        self.setup_section: str | None = None

        layout = page_layout(self, "Выгрузка", "")
        layout.setSpacing(8)
        self.write_summary = ""
        summary_row = QHBoxLayout()
        self.summary_label = label("", "subtitle")
        summary_row.addWidget(self.summary_label, 1)
        self.summary_button = icon_button("Подробности…", "view", "secondaryButton")
        self.summary_button.clicked.connect(self.show_write_summary)
        summary_row.addWidget(self.summary_button)
        layout.addLayout(summary_row)
        self.details_dialog = QDialog(self)
        self.details_dialog.setWindowTitle("Подробности выгрузки")
        self.details_dialog.resize(460, 260)
        details_layout = QVBoxLayout(self.details_dialog)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        details_layout.addWidget(self.details)
        close_details = icon_button("Закрыть", "back")
        close_details.clicked.connect(self.details_dialog.accept)
        details_layout.addWidget(close_details)
        controls = QHBoxLayout()
        controls.setSpacing(8)
        self.upload_button = icon_button(
            "Выгрузить на выбранные весы", "export", "primaryButton"
        )
        self.upload_button.clicked.connect(self.upload)
        self.cancel_upload_button = icon_button(
            "Отменить выгрузку", "back", "secondaryButton"
        )
        self.cancel_upload_button.clicked.connect(self.cancel_upload)
        self.stop_upload_button = icon_button(
            "Остановить после текущих весов", "back", "secondaryButton"
        )
        self.stop_upload_button.setToolTip(
            "Дождаться завершения записи и сверки на текущих весах. "
            "На следующие весы данные не отправятся."
        )
        self.stop_upload_button.clicked.connect(self.request_upload_stop)
        self.retry_button = icon_button(
            "Повторить выгрузку", "refresh", "secondaryButton"
        )
        self.retry_button.setToolTip(
            "Повторить на весах с ошибками, пока подготовленные цены актуальны."
        )
        self.retry_button.clicked.connect(self.retry)
        self.check_button = icon_button(
            "Проверить связь", "diagnostics", "secondaryButton"
        )
        self.check_button.clicked.connect(self.check)
        self.settings_button = icon_button(
            "Перейти в настройки", "settings", "primaryButton"
        )
        self.settings_button.clicked.connect(self.open_settings)
        for control in (
            self.upload_button,
            self.cancel_upload_button,
            self.stop_upload_button,
            self.retry_button,
        ):
            controls.addWidget(control)
        controls.addStretch()
        controls.addWidget(self.settings_button)
        self.settings_button.hide()
        layout.addLayout(controls)

        self.selection_bar = QWidget()
        selection = QHBoxLayout(self.selection_bar)
        selection.setContentsMargins(0, 0, 0, 0)
        selection.setSpacing(8)
        self.selection_label = label("", "subtitle")
        selection.addWidget(self.selection_label)
        self.scale_group = QComboBox()
        self.scale_group.setAccessibleName("Мои весы: выбрать группу")
        self.scale_group.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.scale_group.setMinimumContentsLength(8)
        self.scale_group.currentIndexChanged.connect(self._select_scale_group)
        selection.addWidget(self.scale_group, 1)
        selection.addStretch()
        self.select_all_button = icon_button("Все", "select", "secondaryButton")
        self.select_all_button.setToolTip("Отметить все весы")
        self.select_all_button.clicked.connect(self.select_all)
        self.clear_selection_button = icon_button("Снять", "clear", "secondaryButton")
        self.clear_selection_button.setToolTip("Снять все отметки")
        self.clear_selection_button.clicked.connect(self.clear_selection)
        selection.addWidget(self.select_all_button)
        selection.addWidget(self.clear_selection_button)
        selection.addWidget(self.check_button)
        layout.addWidget(self.selection_bar)

        self.scales = table(
            ["✓", "Весы", "Ассортимент", "Результат", "Полная: дата"], 3
        )
        self.scales.horizontalHeader().setMinimumSectionSize(32)
        self.scales.verticalHeader().setDefaultSectionSize(30)
        self.scales.setWordWrap(False)
        self.scales.setColumnWidth(0, 34)
        self.scales.setColumnWidth(1, 96)
        self.scales.setColumnWidth(2, 105)
        self.scales.setColumnWidth(4, 106)
        full_upload = self.scales.horizontalHeaderItem(4)
        if full_upload is not None:
            full_upload.setToolTip("Дата и время последней полной выгрузки")
        self.scales.itemChanged.connect(self.check_changed)
        self.scales.itemSelectionChanged.connect(self.show_details)
        layout.addWidget(self.scales, 1)

        if self.history is None:
            layout.addWidget(
                label(
                    "Журнал недоступен. Выгрузка работает без записи в журнал.",
                    "subtitle",
                )
            )
        self.status = label("", "status")
        self.scales.setAccessibleName("Весы для выгрузки")
        self.scales.setAccessibleDescription(
            "Стрелки выбирают строку. Нажмите пробел в первом столбце, чтобы отметить весы."
        )
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setAccessibleName("Ход выгрузки")
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(5)
        self.progress.hide()
        layout.addWidget(self.progress)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.collect_results)
        self.reload_settings()

    def reload_settings(self) -> None:
        self.loading = True
        try:
            self.scales.setRowCount(0)
            self.rows.clear()
            self.outcomes.clear()
            self.details_text.clear()
            self.prepared = None
            self.prepared_keys.clear()
            self.prepared_results.clear()
            self.snapshot_keys.clear()
            self.snapshot_read_at = None
            self.retry_keys.clear()
            self.active_keys.clear()
            self.upload_run_id = None
            self.check_run_id = None
            self.settings = None
            if not self.storage.path.exists():
                self.setup_section = "source"
                self.status.setText(
                    "Начните с подключения к 1С, затем настройте сопоставление полей."
                )
            else:
                try:
                    self.settings = parse_settings(self.storage.read())
                except (OSError, ValueError) as error:
                    self.setup_section = self._setup_section() or "source"
                    self.status.setText(
                        f"Настройки не загружены: {describe_error(error)}"
                    )
                else:
                    self.setup_section = self._setup_section()
                    for key, scale in self.settings.scales.items():
                        row = self.scales.rowCount()
                        self.rows[key] = row
                        self.scales.insertRow(row)
                        chosen = QTableWidgetItem()
                        chosen.setFlags(
                            Qt.ItemFlag.ItemIsEnabled
                            | Qt.ItemFlag.ItemIsUserCheckable
                            | Qt.ItemFlag.ItemIsSelectable
                        )
                        chosen.setCheckState(
                            Qt.CheckState.Checked
                            if len(self.settings.scales) == 1
                            else Qt.CheckState.Unchecked
                        )
                        chosen.setData(Qt.ItemDataRole.UserRole, key)
                        self.scales.setItem(row, 0, chosen)
                        name = QTableWidgetItem(scale.name)
                        name.setToolTip(scale.name)
                        self.scales.setItem(row, 1, name)
                        title = profile_title(self.settings, scale.profile)
                        assortment = QTableWidgetItem(title)
                        assortment.setToolTip(title)
                        self.scales.setItem(row, 2, assortment)
                        self.set_result(
                            key,
                            "Не подготовлено",
                            detail="Весы ещё не подготовлены.",
                        )
                        last = self.last_success.get(journal_target(key, scale))
                        self._set_last_success(row, last)
                    self._show_ready_status()
                    if self.settings.disabled_scale_errors:
                        self.status.setText(
                            self.status.text()
                            + " Проверьте отключённые весы в настройках: "
                            + ", ".join(self.settings.disabled_scale_errors)
                            + "."
                        )
            self.scale_group.clear()
            self.scale_group.addItem("Мои весы: вручную")
            if self.settings is not None:
                for key, group in self.settings.scale_groups.items():
                    available = len(self.rows.keys() & set(group.members))
                    count = (
                        f"{available} из {len(group.members)}"
                        if available != len(group.members)
                        else str(available)
                    )
                    self.scale_group.addItem(f"{group.name} ({count})", key)
        finally:
            self.loading = False
        self.update_buttons()

    def _setup_section(self) -> str | None:
        try:
            normalized = normalize_mappings(self.storage.read())
        except (OSError, ValueError):
            return "source"
        sources = normalized.get("sources")
        if not isinstance(sources, dict):
            return "source"
        configured_sources = {
            key for key, entry in sources.items() if isinstance(entry, dict) and entry
        }
        mappings = normalized.get("mappings")
        if not isinstance(mappings, dict) or not any(
            isinstance(entry, dict) and entry.get("source") in configured_sources
            for entry in mappings.values()
        ):
            return "source"
        profiles = normalized.get("profiles")
        if not isinstance(profiles, dict) or not profiles:
            return "profiles"
        scales = normalized.get("scales")
        if not isinstance(scales, dict) or not scales:
            return "scales"
        for entry in scales.values():
            if isinstance(entry, dict) and entry.get("enabled", True):
                return None
        return "scales"

    def _show_ready_status(self) -> None:
        if self.rows:
            self.status.setText(
                f"Включено устройств: {len(self.rows)}. "
                "Отметьте весы и нажмите «Выгрузить на выбранные весы»."
            )
        elif self.setup_section == "source":
            if self.settings is not None and self.settings.sources:
                self.status.setText(
                    "Подключение сохранено. Настройте сопоставление полей для 1С."
                )
            else:
                self.status.setText(
                    "Начните с подключения к 1С, затем настройте сопоставление полей."
                )
        elif self.setup_section == "profiles":
            self.status.setText(
                "Подключение сохранено. Создайте ассортимент для весов."
            )
        elif self.setup_section == "scales":
            self.status.setText(
                "Нет включённых весов. Добавьте или включите весы в настройках."
            )

    def selected_keys(self) -> list[str]:
        return [
            key
            for key, row in sorted(self.rows.items(), key=lambda entry: entry[1])
            if self._checked(row)
        ]

    def _checked(self, row: int) -> bool:
        item = self.scales.item(row, 0)
        return item is not None and item.checkState() == Qt.CheckState.Checked

    def _catalog_for(self, key: str) -> PreparationResult | None:
        if self.settings is None or self.prepared is None:
            return None
        return self.prepared.get(self.settings.scales[key].profile)

    def upload_keys(self) -> list[str]:
        if not self.prepared:
            return []
        selected = set(self.selected_keys())
        return [
            key
            for key in self.prepared_keys
            if key in self.rows
            and key in selected
            and isinstance(self._catalog_for(key), CatalogResult)
        ]

    def _retry_ready(self) -> list[str]:
        selected = set(self.selected_keys())
        return [
            key
            for key in self.retry_keys
            if key in selected and isinstance(self._catalog_for(key), CatalogResult)
        ]

    def pending_retry(self) -> tuple[str, int] | None:
        """Попытка, которую ещё можно повторить, независимо от отметок весов."""
        if self.upload_run_id is None or self._snapshot_expired():
            return None
        if any(
            isinstance(self._catalog_for(key), CatalogResult) for key in self.retry_keys
        ):
            return self.upload_run_id, self.upload_attempt
        return None

    def update_buttons(self) -> None:
        busy = self.job is not None
        selected = self.selected_keys()
        ready_keys = self.upload_keys()
        retry_keys = self._retry_ready()
        ready = bool(ready_keys)
        retry = bool(retry_keys)
        confirm = ready and not busy
        stop = self.upload_stop
        can_stop = busy and stop is not None and len(self.active_keys) > 1
        self.selection_label.setText(f"Выбрано: {len(selected)}")
        selected_names = (
            [self.settings.scales[key].name for key in selected]
            if self.settings is not None
            else []
        )
        self.selection_label.setToolTip("\n".join(selected_names))
        self.upload_button.setVisible(bool(self.rows) and not can_stop)
        self.upload_button.setText(
            "Подтвердить частичную выгрузку"
            if confirm
            else "Выгрузить на выбранные весы"
        )
        self.upload_button.setToolTip(
            "Записать только данные из сводки."
            if confirm
            else "\n".join(
                ["Получить цены из 1С и записать на выбранные весы:", *selected_names]
            )
        )
        self.cancel_upload_button.setVisible(confirm)
        self.stop_upload_button.setVisible(can_stop)
        stopping = stop is not None and stop.is_set()
        self.stop_upload_button.setEnabled(can_stop and not stopping)
        self.stop_upload_button.setText(
            "Остановка запрошена…" if stopping else "Остановить после текущих весов"
        )
        self.retry_button.setVisible(bool(self.retry_keys) and not ready)
        self.retry_button.setText(f"Повторить выгрузку ({len(retry_keys)})")
        self.check_button.setVisible(bool(self.rows) and not ready)
        self.scales.setVisible(bool(self.rows))
        self.selection_bar.setVisible(bool(self.rows) and not confirm)
        groups_available = self.scale_group.count() > 1
        self.selection_label.setVisible(not groups_available)
        self.scale_group.setVisible(groups_available)
        self.scale_group.setToolTip(
            f"{self.scale_group.currentText()}\nВыбрано: {len(selected)}"
        )
        self.scale_group.setEnabled(not busy)
        self.select_all_button.setVisible(len(self.rows) > 1)
        self.clear_selection_button.setVisible(len(self.rows) > 1)
        self.upload_button.setEnabled(
            not busy and self.settings is not None and bool(selected)
        )
        self.retry_button.setEnabled(not busy and retry)
        self.check_button.setEnabled(
            not busy and self.settings is not None and bool(selected)
        )
        self.settings_button.setVisible(self.setup_section is not None)
        if self.setup_section:
            self.settings_button.setText(
                {
                    "source": "Настроить подключение к 1С…",
                    "profiles": "Создать ассортимент…",
                    "scales": "Настроить весы…",
                }[self.setup_section]
            )
        self.settings_button.setEnabled(not busy)
        self.select_all_button.setEnabled(not busy and bool(self.rows))
        self.clear_selection_button.setEnabled(not busy and bool(self.rows))
        self._set_checks_enabled(not busy)
        self.write_summary = (
            "" if busy else self._write_summary_text(ready_keys, retry_keys, selected)
        )
        if confirm:
            ready_catalogs = [
                catalog
                for key in ready_keys
                if isinstance(catalog := self._catalog_for(key), CatalogResult)
            ]
            skipped = sum(len(catalog.skipped) for catalog in ready_catalogs)
            excluded = sum(len(catalog.excluded) for catalog in ready_catalogs)
            inactive = sum(catalog.inactive_exclusions for catalog in ready_catalogs)
            summary = f"Готово весов: {len(ready_keys)} из {len(selected)}."
            if skipped:
                summary += f" Пропусков по весам: {skipped}."
            if excluded:
                summary += f" Исключено вручную: {excluded}."
            if inactive:
                summary += f" Исключений вне текущего отбора: {inactive}."
        elif retry and not busy:
            summary = f"Весов для повтора: {len(retry_keys)}."
        else:
            summary = ""
        if summary and self.snapshot_read_at is not None:
            read_at = self.snapshot_read_at.astimezone().strftime("%H:%M")
            summary += f" Цены из 1С на {read_at}."
        self.summary_label.setText(summary)
        self.summary_label.setVisible(bool(summary))
        self.show_details()

    def show_write_summary(self) -> None:
        detail = self._selected_detail()
        if not (self.write_summary or detail):
            return
        self.details.setPlainText(
            "\n\n".join(section for section in (self.write_summary, detail) if section)
        )
        self.details_dialog.open()

    def _write_summary_text(
        self, ready_keys: list[str], retry_keys: list[str], selected: list[str]
    ) -> str:
        settings = self.settings
        prepared = self.prepared
        keys = ready_keys or retry_keys
        if settings is None or prepared is None or not keys:
            return ""

        if ready_keys:
            lines = [f"К записи: {len(keys)} из {len(selected)} отмеченных весов."]
        else:
            lines = [f"К повторной записи: весы с ошибками ({len(keys)})."]

        targets: dict[str, list[str]] = {}
        for key in keys:
            scale = settings.scales[key]
            targets.setdefault(scale.profile, []).append(scale.name)
        for profile, names in targets.items():
            result = prepared[profile]
            assert isinstance(result, CatalogResult)
            line = (
                f"«{profile_title(settings, profile)}» — {', '.join(names)}. "
                f"Товаров на каждых весах: {len(result.products)}, "
                f"пропущено: {len(result.skipped)}."
            )
            if result.excluded:
                line += f" Исключено вручную: {len(result.excluded)}."
            if result.inactive_exclusions:
                line += (
                    f" Исключений вне текущего отбора: {result.inactive_exclusions}."
                )
            lines.append(line)
            summary = result.summary
            lines.extend(f"  • {reason}" for reason in summary.skipped)
            lines.extend(f"  • {reason}" for reason in warning_lines(summary))
            if result.excluded:
                lines.extend(
                    f"  • {name} — исключён вручную" for name in result.excluded
                )
            if result.inactive_exclusions:
                lines.append("  • Позиции вне текущего отбора не перечисляются.")
        if ready_keys and (excluded := set(selected).difference(keys)):
            names = ", ".join(
                settings.scales[key].name for key in selected if key in excluded
            )
            lines.append(f"Не получат данные: {names}. Подготовка не удалась.")
        if any(
            isinstance(result := self._catalog_for(key), CatalogResult)
            and result.skipped
            for key in keys
        ):
            lines.append(
                "Ранее записанные данные пропущенных товаров останутся на весах."
            )
        if any(
            isinstance(result := self._catalog_for(key), CatalogResult)
            and result.excluded
            for key in keys
        ):
            lines.append(
                "Исключённые вручную товары не отправляются на весы; "
                "прежние записи на весах не удаляются."
            )
        return "\n".join(lines)

    def _set_checks_enabled(self, enabled: bool) -> None:
        self.updating = True
        try:
            for row in range(self.scales.rowCount()):
                item = self.scales.item(row, 0)
                if item is None:
                    continue
                flags = item.flags()
                if enabled:
                    flags |= Qt.ItemFlag.ItemIsUserCheckable
                else:
                    flags &= ~Qt.ItemFlag.ItemIsUserCheckable
                item.setFlags(flags)
        finally:
            self.updating = False

    def check_changed(self, item: QTableWidgetItem) -> None:
        if self.loading or self.updating or item.column() != 0:
            return
        self.scale_group.setCurrentIndex(0)
        if self.prepared_keys:
            self.invalidate_prepare("Выбор весов изменён. Запустите новую выгрузку.")
        else:
            self.update_buttons()

    def _select_scale_group(self) -> None:
        settings = self.settings
        group_key = self.scale_group.currentData()
        if self.loading or self.job is not None or settings is None:
            return
        if group_key is None:
            self.update_buttons()
            self._show_ready_status()
            return
        group = settings.scale_groups[group_key]
        keys = self.rows.keys() & set(group.members)
        self._replace_checked(keys)
        if self.prepared_keys:
            self.invalidate_prepare("Группа весов изменена. Запустите новую выгрузку.")
        else:
            self.update_buttons()
            if keys:
                self.status.setText("Проверьте выбранные весы перед выгрузкой.")
        if not keys:
            self.status.setText("В выбранной группе нет включённых весов.")

    def select_all(self) -> None:
        self._set_all_checked(True)

    def clear_selection(self) -> None:
        self._set_all_checked(False)

    def _set_all_checked(self, checked: bool) -> None:
        if self.job is not None:
            return
        self.scale_group.setCurrentIndex(0)
        self._replace_checked(set(self.rows) if checked else set())
        if self.prepared_keys:
            self.invalidate_prepare("Выбор весов изменён. Запустите новую выгрузку.")
        else:
            self.update_buttons()

    def _replace_checked(self, keys: set[str]) -> None:
        self.updating = True
        try:
            for key, row in self.rows.items():
                item = self.scales.item(row, 0)
                if item is not None:
                    item.setCheckState(
                        Qt.CheckState.Checked
                        if key in keys
                        else Qt.CheckState.Unchecked
                    )
        finally:
            self.updating = False

    def invalidate_prepare(self, message: str = "") -> None:
        self.prepared = None
        self.prepared_keys.clear()
        self.prepared_results.clear()
        self.upload_run_id = None
        self.snapshot_keys.clear()
        self.snapshot_read_at = None
        self.retry_keys.clear()
        self.outcomes.clear()
        self.reset_results()
        if message:
            self.status.setText(message)
        self.update_buttons()

    def reset_results(self) -> None:
        self.details_text.clear()
        for key in self.rows:
            self.set_result(key, "Не подготовлено", detail="Весы ещё не подготовлены.")
        self.scales.clearSelection()

    def cancel_upload(self) -> None:
        if self.job is None and self.prepared_keys:
            self.invalidate_prepare("Выгрузка отменена. Данные на весах не изменены.")

    def upload(self) -> None:
        """Прочитать свежие данные либо подтвердить показанную частичную выгрузку."""
        if self.job is not None:
            return
        if self.prepared_keys:
            if self._snapshot_expired():
                self._offer_fresh_group()
            else:
                self._start_upload(self.upload_keys())
        else:
            self._start_prepare()

    def _snapshot_expired(self) -> bool:
        return (
            self.snapshot_read_at is not None and monotonic() >= self.snapshot_deadline
        )

    def _start_prepare(self, keys: list[str] | None = None) -> None:
        settings = self.settings
        if settings is None or self.job is not None:
            return
        if keys is None:
            keys = self.selected_keys()
        if not keys:
            return
        self.prepared = None
        self.prepared_keys.clear()
        self.prepared_results.clear()
        self.snapshot_keys = keys.copy()
        self.upload_run_id = uuid4().hex
        self.upload_attempt = 0
        self.snapshot_read_at = datetime.now(UTC)
        self.snapshot_deadline = monotonic() + PREPARED_MAX_AGE_SECONDS
        self.retry_keys.clear()
        self.outcomes.clear()
        self.history_failed = False
        self.reset_results()
        self.job_action = "prepare"
        self.action = "sync"
        self.active_keys = keys
        for key in keys:
            self.set_result(
                key, "Подготовка…", detail="Идёт чтение товаров и цен из 1С."
            )
        self.status.setText("Подготовка: чтение товаров и цен из 1С…")
        self.progress.setRange(0, 0)
        self.progress.show()
        self.job = self.executor.submit(
            self._prepare, settings, keys, self.storage.get_secret
        )
        self.update_buttons()
        self.busy_changed.emit(True)
        self.timer.start(80)

    def _prepare(
        self, settings: Settings, keys: list[str], get_secret
    ) -> tuple[dict[str, PreparationResult], str]:
        with Trace("Подготовка выгрузки", self.storage.path.parent) as trace:
            result = asyncio.run(
                prepare_upload(settings, keys, get_secret, trace=trace)
            )
        return result, trace.reference

    def retry(self) -> None:
        if self.job is not None or not self._retry_ready():
            return
        if self._snapshot_expired():
            self._offer_fresh_group()
            return
        self.history_failed = False
        self._start_upload(self._retry_ready(), retry=True)

    def _offer_fresh_group(self) -> None:
        settings = self.settings
        if settings is None:
            return
        keys = self.snapshot_keys.copy()
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        message = QMessageBox(self)
        message.setWindowTitle("Цены устарели")
        message.setTextFormat(Qt.TextFormat.PlainText)
        message.setText(
            "Заново прочитать цены из 1С и обновить всю исходную группу?\n\n"
            + "\n".join(settings.scales[key].name for key in keys)
        )
        message.setStandardButtons(yes | no)
        message.setDefaultButton(no)
        if message.exec() != yes:
            return
        self.scale_group.setCurrentIndex(0)
        self._replace_checked(set(keys))
        self._start_prepare(keys)

    def _start_upload(
        self, keys: list[str], *, continuing: bool = False, retry: bool = False
    ) -> None:
        settings = self.settings
        if (
            settings is None
            or self.job is not None
            or self.prepared is None
            or not keys
        ):
            return
        keys = [
            key
            for key in keys
            if key in self.rows and isinstance(self._catalog_for(key), CatalogResult)
        ]
        if not keys:
            return
        if retry:
            self.upload_attempt += 1
        self.job_action = "upload"
        self.action = "sync"
        self.active_keys = keys
        self.retry_keys = [key for key in self.retry_keys if key not in keys]
        self.scales.clearSelection()
        for key in keys:
            self.outcomes.pop(key, None)
            self.set_result(
                key,
                "Ожидание выгрузки",
                detail="Подготовленный ассортимент будет записан на весы.",
            )
        self.status.setText("Выгрузка подготовленного ассортимента…")
        self.progress.setRange(0, len(keys))
        self.progress.setValue(0)
        self.progress.show()
        stop = Event()
        self.upload_stop = stop
        self.job = self.executor.submit(
            run_scales,
            settings,
            keys,
            "sync",
            self.storage.get_secret,
            self.events.put,
            self.events.put,
            prepared=self.prepared,
            diagnostics_directory=self.storage.path.parent,
            on_scale_progress=self.events.put,
            stop_requested=stop.is_set,
        )
        self.update_buttons()
        if not continuing:
            self.busy_changed.emit(True)
        self.timer.start(80)

    def request_upload_stop(self) -> None:
        if (
            self.upload_stop is not None
            and self.job is not None
            and not self.job.done()
        ):
            self.upload_stop.set()
            self.update_buttons()

    def check(self) -> None:
        settings = self.settings
        if settings is None or self.job is not None:
            return
        keys = self.selected_keys()
        if not keys:
            return
        self.job_action = "check"
        self.action = "check"
        self.check_run_id = uuid4().hex
        self.active_keys = keys
        self.history_failed = False
        self.scales.clearSelection()
        for key in keys:
            self.outcomes.pop(key, None)
            self.set_result(
                key, "Ожидание проверки", detail="Проверка связи не меняет весы."
            )
        self.status.setText("Проверка связи с весами…")
        self.progress.setRange(0, 0)
        self.progress.show()
        self.job = self.executor.submit(
            run_scales,
            settings,
            keys,
            "check",
            self.storage.get_secret,
            self.events.put,
            self.events.put,
            diagnostics_directory=self.storage.path.parent,
        )
        self.update_buttons()
        self.busy_changed.emit(True)
        self.timer.start(80)

    def start(self, action: Action, *, retry: bool = False) -> None:
        if action == "check":
            self.check()
        elif retry:
            self.retry()
        else:
            self.upload()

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
            elif isinstance(event, ScaleProgress):
                assert self.settings is not None
                name = self.settings.scales[event.key].name
                self.status.setText(
                    f"{name} ({event.index} из {event.total}): {event.message}"
                )
                self.set_result(event.key, event.message)
                self.show_details()
            else:
                self.show_outcome(event)
                if self.job_action == "upload":
                    self.progress.setValue(self.progress.value() + 1)
        if not finished:
            return
        action = self.job_action
        self.timer.stop()
        self.progress.hide()
        self.job = None
        self.upload_stop = None
        try:
            result = job.result()
        except Timeout:
            self.fail_job("Другая выгрузка или проверка весов уже выполняется.")
        except Exception as error:
            stage = {
                "prepare": "Подготовка выгрузки",
                "upload": "Выгрузка на весы",
                "check": "Проверка связи",
            }.get(action, "Обмен с весами")
            self.fail_job(unexpected_error(stage, error))
        else:
            if action == "prepare":
                if self.finish_prepare(*result):
                    if self._snapshot_expired():
                        self.status.setText(
                            "Подготовка заняла слишком много времени. Получите цены заново."
                        )
                    else:
                        self._start_upload(self.upload_keys(), continuing=True)
                        return
            elif action == "upload":
                self.finish_upload()
            else:
                self.finish_check()
        self.update_buttons()
        self.busy_changed.emit(False)

    def fail_job(self, message: str) -> None:
        if self.job_action == "prepare":
            self.prepared = None
            self.prepared_keys.clear()
            self.prepared_results.clear()
            self.retry_keys = []
            for key in self.active_keys:
                self.set_result(key, f"Ошибка подготовки · {message}", ERROR_COLOR)
                self._record_failure("prepare", key, message)
            self.status.setText(f"Подготовка не выполнена. {message}")
            announce(self.status, self.status.text())
            return
        self.mark_unfinished(message)
        if self.job_action == "upload":
            self.prepared_keys.clear()
            self.status.setText(
                f"Выгрузка прервана. {message} "
                "Повторите на весах с ошибками или запустите новую выгрузку."
            )
        else:
            self.status.setText(f"Проверка прервана. {message}")
        announce(self.status, self.status.text())

    def mark_unfinished(self, message: str = "Операция не вернула результат.") -> None:
        for key in self.active_keys:
            if key not in self.outcomes:
                self.set_result(key, "Не выполнено", ERROR_COLOR, detail=message)
                self._record_failure(self.action, key, message)
                if self.action == "sync":
                    self.add_retry(key)

    def _record_failure(self, action: HistoryAction, key: str, message: str) -> None:
        assert self.settings is not None
        scale = self.settings.scales[key]
        self.record_outcome(
            action,
            Outcome(key, scale.name, OutcomeStatus.ERROR, message),
            journal_target(key, scale),
        )

    def add_retry(self, key: str) -> None:
        if key not in self.retry_keys:
            self.retry_keys.append(key)

    def finish_prepare(
        self, prepared: dict[str, PreparationResult], reference: str
    ) -> bool:
        settings = self.settings
        if settings is None:
            return False
        self.prepared = dict(prepared) if isinstance(prepared, dict) else {}
        self.prepared_keys = list(self.active_keys)
        self.prepared_results.clear()
        ready = 0
        has_skips = False
        for key in self.prepared_keys:
            profile = settings.scales[key].profile
            result = self.prepared.get(profile)
            if result is None:
                result = PreparationError(
                    "prepare",
                    settings.profiles[profile].source_id,
                    profile,
                    "Ассортимент не подготовлен.",
                )
                self.prepared[profile] = result
            self.prepared_results[key] = result
            if isinstance(result, PreparationError):
                detail = result.message
                self.set_result(
                    key,
                    f"Ошибка подготовки · {first_line(detail)}",
                    ERROR_COLOR,
                    detail=detail,
                )
            else:
                ready += 1
                message = f"Подготовлено · {len(result.products)} товаров"
                if result.skipped:
                    has_skips = True
                    message += f" · пропущено {len(result.skipped)}"
                detail = (
                    f"Ассортимент: {profile_title(settings, profile)}.\n"
                    f"Подготовлено товаров: {len(result.products)}."
                )
                if result.excluded:
                    message += f" · исключено вручную {len(result.excluded)}"
                if result.inactive_exclusions:
                    message += f" · исключений вне отбора {result.inactive_exclusions}"
                if notes := catalog_notes(result.summary):
                    detail += "\n\n" + notes
                self.set_result(
                    key,
                    message,
                    PARTIAL_COLOR if result.skipped else OK_COLOR,
                    detail=detail,
                )
            self.record_outcome(
                "prepare",
                Outcome(
                    key,
                    settings.scales[key].name,
                    catalog_status(result),
                    detail,
                    reference,
                ),
                journal_target(key, settings.scales[key]),
            )
        if not ready:
            self.status.setText("Подготовка не удалась. Исправьте ошибки и повторите.")
            announce(self.status, self.status.text())
            row = self._first_row(self._failed_keys())
            self.prepared_keys.clear()
            self.snapshot_read_at = None
            if row is not None:
                self.scales.selectRow(row)
            return False
        if has_skips or ready < len(self.prepared_keys):
            self.status.setText(
                "Будет частичная выгрузка. Пропуски останутся без изменений."
            )
            announce(
                self.status,
                "Частичная выгрузка ждёт подтверждения. " + self.status.text(),
            )
            return False
        return True

    def _failed_keys(self) -> list[str]:
        return [
            key
            for key in self.prepared_keys
            if isinstance(self.prepared_results.get(key), PreparationError)
        ]

    def _first_row(self, keys: list[str]) -> int | None:
        for key in keys:
            row = self.rows.get(key)
            if row is not None:
                return row
        return None

    def finish_upload(self) -> None:
        self.mark_unfinished()
        delivered = [
            outcome
            for key in self.active_keys
            if (outcome := self.outcomes.get(key)) is not None and outcome.ok
        ]
        partial = sum(outcome.partial for outcome in delivered)
        unprocessed = sum(
            self.outcomes[key].unprocessed
            for key in self.active_keys
            if key in self.outcomes
        )
        ok = len(delivered) - partial
        journal = " Журнал недоступен." if self.history_failed else ""
        excluded = len(self.prepared_keys) - len(self.active_keys)
        failed = len(self.active_keys) - len(delivered) - unprocessed
        summary = (
            f"Выгрузка: полностью — {ok}, частично — {partial}, ошибок — {failed}."
        )
        if excluded > 0:
            summary += f" Не подготовлено: {excluded}."
        if unprocessed:
            summary += f" Выгрузка остановлена. Не обработано: {unprocessed}."
        if self.retry_keys:
            self.status.setText(
                f"{summary} Повторите на отмеченных весах с ошибками "
                f"или запустите новую выгрузку.{journal}"
            )
        else:
            self.status.setText(summary + journal)
        announce(self.status, self.status.text())
        self.prepared_keys.clear()

    def _set_last_success(self, row: int, value: str | None) -> None:
        timestamp = local_time(value) if value else "—"
        item = QTableWidgetItem(timestamp.split(" ", 1)[0])
        item.setToolTip(timestamp)
        self.scales.setItem(row, 4, item)

    def finish_check(self) -> None:
        self.mark_unfinished()
        ok = sum(
            1
            for key in self.active_keys
            if key in self.outcomes and self.outcomes[key].ok
        )
        journal = " Журнал недоступен." if self.history_failed else ""
        self.status.setText(
            f"Проверка связи: успешно на {ok} из {len(self.active_keys)} устройств."
            f"{journal}"
        )
        announce(self.status, self.status.text())

    def set_result(
        self,
        key: str,
        message: str,
        color: QColor = RESULT_COLOR,
        *,
        detail: str | None = None,
    ) -> None:
        row = self.rows.get(key)
        if row is None:
            return
        item = QTableWidgetItem(first_line(message))
        item.setToolTip(detail or message)
        item.setForeground(QColor(color))
        if color == OK_COLOR:
            item.setIcon(glyph_icon("success"))
        elif color == ERROR_COLOR:
            item.setIcon(glyph_icon("error", color.name()))
        self.scales.setItem(row, 3, item)
        self.details_text[key] = detail if detail is not None else message

    def show_outcome(self, outcome: Outcome) -> None:
        assert self.settings is not None
        key = outcome.key
        target = journal_target(key, self.settings.scales[key])
        self.outcomes[key] = outcome
        if self.action == "sync":
            if outcome.ok and not outcome.partial:
                now = datetime.now(UTC).isoformat(timespec="seconds")
                self.last_success[target] = now
                self._set_last_success(self.rows[key], now)
            elif not outcome.ok and not outcome.unprocessed:
                self.add_retry(key)
        if outcome.unprocessed:
            self.set_result(key, "Не обработано", detail=outcome.message)
        elif outcome.ok:
            self.set_result(
                key,
                f"Частично · {first_line(outcome.message)}"
                if outcome.partial
                else first_line(outcome.message),
                PARTIAL_COLOR if outcome.partial else OK_COLOR,
                detail=outcome.message,
            )
        else:
            self.set_result(
                key,
                f"Ошибка · {first_line(outcome.message)}",
                ERROR_COLOR,
                detail=outcome.message,
            )
            if not self.scales.selectedItems():
                self.scales.selectRow(self.rows[key])
        self.show_details()
        self.record_outcome(self.action, outcome, target)

    def record_outcome(
        self, action: HistoryAction, outcome: Outcome, target: str
    ) -> None:
        if self.history is None:
            return
        run_id = self.check_run_id if action == "check" else self.upload_run_id
        attempt = self.upload_attempt if action == "sync" else 0
        snapshot: dict[str, str] = {}
        if action in ("prepare", "sync") and self.settings is not None:
            scale = self.settings.scales.get(outcome.key)
            if scale is not None:
                snapshot = {
                    "source_title": profile_source_title(self.settings, scale.profile),
                    "assortment_title": profile_title(self.settings, scale.profile),
                }
        try:
            self.history.record(
                action,
                outcome,
                target,
                run_id=run_id,
                attempt=attempt,
                **snapshot,
            )
        except (sqlite3.Error, OSError):
            self.history_failed = True

    def _selected_detail(self) -> str:
        selected = self.scales.selectedItems()
        if not selected or self.settings is None:
            return ""
        row = selected[0].row()
        key = next((key for key, value in self.rows.items() if value == row), None)
        if key is None or not (detail := self.details_text.get(key)):
            return ""
        return f"{self.settings.scales[key].name}\n{detail}"

    def show_details(self) -> None:
        self.summary_button.setVisible(
            bool(self.write_summary or self._selected_detail())
        )

    def open_settings(self) -> None:
        self.settings_requested.emit(self.setup_section or "source")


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
        self.update_notice = QFrame()
        self.update_notice.setObjectName("panel")
        update_layout = QVBoxLayout(self.update_notice)
        update_heading = QHBoxLayout()
        self.update_message = label("")
        update_heading.addWidget(self.update_message, 1)
        update_layout.addLayout(update_heading)
        self.update_wait = label("", "subtitle")
        self.update_wait.hide()
        update_layout.addWidget(self.update_wait)
        self.update_progress = QProgressBar()
        self.update_progress.setRange(0, 100)
        self.update_progress.setTextVisible(False)
        self.update_progress.setFixedHeight(5)
        self.update_progress.hide()
        update_layout.addWidget(self.update_progress)
        update_actions = QHBoxLayout()
        self.update_install = icon_button(
            "Установить и перезапустить", "export", "primaryButton"
        )
        self.update_install.clicked.connect(self.install_update)
        update_actions.addWidget(self.update_install)
        self.update_release = icon_button(
            "Открыть страницу релиза", "external", "secondaryButton"
        )
        self.update_release.clicked.connect(self.open_update_release)
        update_heading.addWidget(self.update_release)
        self.update_notes = icon_button("Что нового…", "view")
        self.update_notes.clicked.connect(self.show_release_notes)
        update_actions.addWidget(self.update_notes)
        self.update_later = icon_button("Позже", "later", "secondaryButton")
        self.update_later.setToolTip(
            "Скрыть это обновление до перезапуска. Установить вручную можно в настройках."
        )
        self.update_later.clicked.connect(self.defer_update)
        update_actions.addWidget(self.update_later)
        update_actions.addStretch(1)
        update_layout.addLayout(update_actions)
        self._notes_dialog = QDialog(self)
        self._notes_dialog.resize(460, 270)
        notes_layout = QVBoxLayout(self._notes_dialog)
        self._notes_text = QPlainTextEdit()
        self._notes_text.setReadOnly(True)
        self._notes_text.setAccessibleName("Изменения в новой версии")
        notes_layout.addWidget(self._notes_text)
        close_notes = icon_button("Закрыть", "back")
        close_notes.clicked.connect(self._notes_dialog.accept)
        notes_layout.addWidget(close_notes)
        self._notes_dialog.finished.connect(self._refresh_update_link)
        update_wrapper = QVBoxLayout()
        update_wrapper.setContentsMargins(26, 12, 26, 0)
        update_wrapper.addWidget(self.update_notice)
        content_layout.addLayout(update_wrapper)
        self.update_notice.hide()
        content_layout.addWidget(self.pages, 1)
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
        self.settings_busy = False
        self.discard_confirmed = False
        self._data_directory = storage.path.parent
        self._update_preferences = load_update_preferences(self._data_directory)
        self._install_target = installer_target()
        if self._install_target is not None and self._version is not None:
            cleanup_old_installers(self._data_directory, self._version)
        self._update: Update | None = None
        self._updates_closed = False
        self._update_job: Future[ReleaseCheck] | None = None
        self._notes_job: Future[str] | None = None
        self._check_started = 0.0
        self._download_job: Future[Path] | None = None
        self._download_events: SimpleQueue[UpdateProgress] = SimpleQueue()
        self._downloaded_installer: Path | None = None
        self._verifying_installer = False
        self._manual_install = False
        self._confirmed_retry_loss: tuple[str, int] | None = None
        self._deferred_version: str | None = None
        self._failed_update: str | None = None
        self._handoff_note = ""
        self._handoff_unreadable = False
        if self._install_target is not None and self._version is not None:
            try:
                self._failed_update, self._handoff_note = check_update_handoff(
                    self._data_directory, self._version
                )
            except ValueError as error:
                self._handoff_unreadable = True
                self._handoff_note = str(error)
        self._auto_install_after = 0.0
        self._update_executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="updates"
        )
        self._update_timer = QTimer(self)
        self._update_timer.setInterval(100)
        self._update_timer.timeout.connect(self.collect_update)
        self._background_update_timer = QTimer(self)
        self._background_update_timer.timeout.connect(self.check_background_updates)
        self._install_timer = QTimer(self)
        self._install_timer.setInterval(1000)
        self._install_timer.timeout.connect(self.try_install_update)
        self.settings.set_installed_version(self._version)
        if self._handoff_note:
            self.settings.set_update_status(self._handoff_note)
            self.settings.set_update_diagnostics(self._handoff_note)
        self.settings.set_can_auto_install(self._install_target is not None)
        self.settings.update_requested.connect(self.check_updates)
        self.settings.install_requested.connect(self.install_update)
        self.settings.release_requested.connect(self.open_update_release)
        self.settings.release_notes_requested.connect(self.show_release_notes)
        self.settings.update_preferences_saved.connect(self.start_update_checks)

    def start_update_checks(self) -> None:
        self._update_preferences = load_update_preferences(self._data_directory)
        if self._update_preferences.background:
            self.check_background_updates()
        else:
            self._background_update_timer.stop()
        self._refresh_update_link()

    def check_background_updates(self) -> None:
        if self._updates_closed or not self._update_preferences.background:
            self._background_update_timer.stop()
            return
        self._background_update_timer.start(UPDATE_CHECK_INTERVAL_MS)
        if self._update_job is not None or self._download_job is not None:
            return
        cached = load_cached_check(self._data_directory)
        now = time()
        interval = UPDATE_CHECK_INTERVAL_MS / 1000
        if (
            cached is not None
            and self._version
            and VERSION.fullmatch(self._version)
            and now - interval < cached.checked_at <= now
        ):
            remaining_ms = int((cached.checked_at + interval - now) * 1000)
            self._background_update_timer.start(max(1, remaining_ms))
            self._show_update_check(cached, reused=True)
            self._refresh_update_link()
            return
        self.check_updates()

    def check_updates(self) -> None:
        if (
            self._updates_closed
            or self._update_job is not None
            or self._download_job is not None
        ):
            return
        if not self._version or not VERSION.fullmatch(self._version):
            message = "Не удалось определить текущую версию."
            self.settings.set_update_status(message)
            self._report_update_check(message, checked_at=int(time()))
            return
        self._check_started = monotonic()
        self.settings.set_update_status("Проверяем обновления…", checking=True)
        self._update_job = self._update_executor.submit(
            asyncio.run, check_for_update(self._version)
        )
        self._update_timer.start()

    def _show_update_check(
        self,
        check: CachedReleaseCheck,
        *,
        duration: float | None = None,
        reused: bool = False,
    ) -> None:
        assert self._version is not None
        update = check.release.update_for(self._version)
        if update != self._update:
            # Запущенные задачи могут завершиться позже. Их результаты и очередь
            # прогресса относятся только к предыдущему выпуску.
            self._download_events = SimpleQueue()
            self._download_job = None
            self._notes_job = None
            self._verifying_installer = False
            self._downloaded_installer = None
            self._manual_install = False
            self._confirmed_retry_loss = None
            self._auto_install_after = 0.0
            self._notes_text.clear()
            if self._notes_dialog.isVisible():
                self._notes_dialog.reject()
        self._update = update
        if update is None:
            message = "Новых стабильных версий нет."
            self.settings.set_update_status(message)
        else:
            message = (
                self._handoff_note
                if self._handoff_unreadable
                or (update.version == self._failed_update and self._handoff_note)
                else f"Доступна версия {update.version}."
            )
            self._update_message(message)
        self._report_update_check(
            message,
            checked_at=check.checked_at,
            http_status=check.release.http_status,
            duration=duration,
            reused=reused,
        )

    def _report_update_check(
        self,
        message: str,
        *,
        checked_at: int,
        http_status: int | None = None,
        duration: float | None = None,
        reused: bool = False,
    ) -> None:
        lines = [
            "Проверка обновлений",
            f"Адрес: {LATEST_RELEASE_URL}",
            f"Текущая версия: {self._version or 'не определена'}",
            f"Время: {datetime.fromtimestamp(checked_at).astimezone().isoformat(timespec='seconds')}",
            f"Результат: {message}",
        ]
        if http_status is not None:
            lines.append(f"HTTP: {http_status}")
        if duration is not None:
            lines.append(f"Длительность: {duration:.2f} с")
        if reused:
            lines.append("Использован результат предыдущей успешной проверки.")
        if self._handoff_note and self._handoff_note != message:
            lines.append(self._handoff_note)
        self.settings.set_update_diagnostics("\n".join(lines))

    def collect_update(self) -> None:
        if self._updates_closed:
            return
        notes = self._notes_job
        if notes is not None and notes.done():
            self._notes_job = None
            try:
                body = notes.result()
            except UpdateCheckError as error:
                body = f"Не удалось загрузить список изменений.\n{error}"
            except Exception as error:
                body = unexpected_error("Загрузка списка изменений", error)
            self._notes_text.setPlainText(
                body or "Для этой версии список изменений не опубликован."
            )
        job = self._update_job
        if job is not None and job.done():
            self._update_job = None
            checked_at = int(time())
            duration = monotonic() - self._check_started
            try:
                release = job.result()
            except Exception as error:
                if isinstance(error, UpdateCheckError):
                    message = str(error)
                    http_status = error.http_status
                else:
                    message = unexpected_error("Проверка обновлений", error)
                    http_status = None
                self.settings.set_update_status(message)
                self._report_update_check(
                    message,
                    checked_at=checked_at,
                    http_status=http_status,
                    duration=duration,
                )
            else:
                check = CachedReleaseCheck(checked_at, release)
                try:
                    save_cached_check(self._data_directory, check)
                except OSError:
                    pass
                if self._background_update_timer.isActive():
                    self._background_update_timer.start(UPDATE_CHECK_INTERVAL_MS)
                self._show_update_check(check, duration=duration)

        download = self._download_job
        download_finished = download is not None and download.done()
        while True:
            try:
                progress = self._download_events.get_nowait()
            except Empty:
                break
            self._show_download_progress(progress)
        if download is not None and download_finished:
            self._download_job = None
            verifying = self._verifying_installer
            self._verifying_installer = False
            try:
                path = download.result()
            except UpdateCheckError as error:
                self._mark_update_failed(str(error))
            except OSError:
                self._mark_update_failed(
                    "Не удалось прочитать или сохранить установщик. Проверьте доступ к папке и свободное место."
                )
            except Exception as error:
                stage = "Проверка установщика" if verifying else "Загрузка установщика"
                self._mark_update_failed(unexpected_error(stage, error))
            else:
                self._downloaded_installer = path
                if verifying:
                    self._launch_verified_update(path)
                    if not self.isVisible():
                        return
                else:
                    self._auto_install_after = monotonic() + AUTO_INSTALL_GRACE_SECONDS
                    self._update_message("Установщик готов.")

        if (
            self._update_job is None
            and self._download_job is None
            and self._notes_job is None
        ):
            self._update_timer.stop()
        self._refresh_update_link()

    def _auto_install_enabled(self) -> bool:
        return (
            self._update is not None
            and self._install_target is not None
            and self._update_preferences.background
            and self._update_preferences.auto_install
            and not self._handoff_unreadable
            and self._update.version
            not in (self._deferred_version, self._failed_update)
        )

    def _refresh_update_link(self) -> None:
        if self._updates_closed:
            return
        available = self._update is not None
        enabled = available and self.exchange.job is None and not self.settings_busy
        notice = (
            self._update is not None and self._update.version != self._deferred_version
        )
        can_install = available and self._install_target is not None
        install_enabled = (
            can_install
            and enabled
            and not self.settings.dirty
            and not self.exchange.prepared_keys
            and self._download_job is None
            and self._update_job is None
        )
        self.update_notice.setVisible(notice)
        self.update_install.setVisible(can_install)
        self.update_install.setEnabled(install_enabled)
        self.update_release.setVisible(
            not can_install
            or self._failed_update is not None
            or self._handoff_unreadable
        )
        self.update_release.setEnabled(enabled)
        notes_available = available and self._notes_job is None
        self.update_notes.setEnabled(notes_available)
        context = ""
        if available and not notice:
            context = "Это обновление отложено до перезапуска."
            context += (
                " Здесь его можно установить вручную."
                if can_install
                else " Страницу релиза можно открыть вручную."
            )
        elif can_install and self._download_job is None:
            reason = self._install_wait_reason(
                protect_retry=self._manual_install or self._auto_install_enabled()
            )
            if reason:
                context = f"Установка ждёт: {reason}."
        self.update_wait.setText(context)
        self.update_wait.setVisible(bool(context) and notice)
        self.settings.set_update_install(available=can_install, enabled=install_enabled)
        self.settings.set_update_context(context, notes_available=notes_available)
        if self._manual_install or self._auto_install_enabled():
            if not self._install_timer.isActive():
                self._install_timer.start()
        else:
            self._install_timer.stop()

    def _show_download_progress(self, progress: UpdateProgress) -> None:
        message = progress.message
        percent = None
        if progress.received is not None and progress.total:
            percent = progress.received * 100 // progress.total
            mib = 1024 * 1024
            downloaded = f"{progress.received / mib:.1f}".replace(".", ",")
            total = f"{progress.total / mib:.1f}".replace(".", ",")
            message = f"Скачиваем установщик: {percent}% ({downloaded} из {total} МиБ)"
        self._update_message(message, checking=True, percent=percent)

    def _update_message(
        self, message: str, *, checking: bool = False, percent: int | None = None
    ) -> None:
        if self.update_message.text() != message:
            self.update_message.setText(message)
        if percent is not None:
            self.update_progress.setValue(percent)
        self.update_progress.setVisible(percent is not None)
        self.settings.set_update_status(message, checking=checking, percent=percent)

    def defer_update(self) -> None:
        if self._update is None:
            return
        self._deferred_version = self._update.version
        self._manual_install = False
        self._refresh_update_link()
        announce(self, "Обновление отложено до перезапуска. Оно доступно в настройках.")

    def show_release_notes(self) -> None:
        update = self._update
        if self._updates_closed or update is None or self._notes_job is not None:
            return
        self._notes_dialog.setWindowTitle(f"Что нового в версии {update.version}")
        self._notes_text.setPlainText("Загружаем список изменений…")
        self._notes_job = self._update_executor.submit(
            asyncio.run, read_release_notes(update)
        )
        self._notes_dialog.open()
        self._update_timer.start()
        self._refresh_update_link()

    def install_update(self) -> None:
        update = self._update
        if self._updates_closed or update is None or self._install_target is None:
            return
        retry = self.exchange.pending_retry()
        if retry is not None:
            yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
            message = QMessageBox(self)
            message.setWindowTitle("Установка обновления")
            message.setText(
                "После перезапуска повторить выгрузку на весы с ошибками "
                "по подготовленным ценам будет нельзя. Потребуется заново "
                "прочитать данные из 1С.\n\nУстановить обновление сейчас?"
            )
            message.setStandardButtons(yes | no)
            message.setDefaultButton(no)
            if message.exec() != yes or self._updates_closed or self._update != update:
                self._manual_install = False
                self._confirmed_retry_loss = None
                self._refresh_update_link()
                return
        self._confirmed_retry_loss = retry
        self._manual_install = True
        self._deferred_version = None
        self._failed_update = None
        self.try_install_update()
        if self.isVisible():
            self._refresh_update_link()

    def try_install_update(self) -> None:
        update, target = self._update, self._install_target
        if (
            self._updates_closed
            or update is None
            or target is None
            or self._download_job is not None
            or self._update_job is not None
            or not (self._manual_install or self._auto_install_enabled())
        ):
            return
        waiting = self._install_wait_reason()
        if waiting:
            self._refresh_update_link()
            return
        if self._downloaded_installer is None:
            self._update_message(
                f"Получаем данные обновления {update.version}…", checking=True
            )
            self._download_job = self._update_executor.submit(
                asyncio.run,
                download_update(
                    update, self._data_directory, on_progress=self._download_events.put
                ),
            )
            self._update_timer.start()
            self._refresh_update_link()
            return
        if not self._manual_install and monotonic() < self._auto_install_after:
            return
        try:
            with operation_lock("exchange"):
                pass
        except Timeout:
            self._update_message(
                "Обновление готово. Дождёмся окончания обмена с весами."
            )
            return
        except OSError:
            self._mark_update_failed("Не удалось подготовить запуск установщика.")
            self._refresh_update_link()
            return
        self._update_message("Перепроверяем установщик перед запуском…", checking=True)
        self._verifying_installer = True
        self._download_job = self._update_executor.submit(
            asyncio.run, verify_downloaded_update(update, self._data_directory)
        )
        self._update_timer.start()
        self._refresh_update_link()

    def _launch_verified_update(self, installer: Path) -> None:
        target, update = self._install_target, self._update
        if (
            self._updates_closed
            or target is None
            or update is None
            or self._version is None
            or not (self._manual_install or self._auto_install_enabled())
        ):
            self._update_message("Обновление готово. Установка отложена.")
            return
        if self._install_wait_reason():
            self._refresh_update_link()
            return
        try:
            with operation_lock("exchange"):
                try:
                    save_update_handoff(
                        self._data_directory, self._version, update.version
                    )
                except OSError:
                    self._handoff_note = (
                        "Не удалось сохранить отметку обновления. Проверьте доступ к "
                        "папке и свободное место или установите обновление вручную со страницы релизов."
                    )
                    self._mark_update_failed(self._handoff_note)
                    return
                self._handoff_unreadable = False
                self._update_message("Запускаем установщик…")
                try:
                    launch_installer(installer, target)
                except (OSError, RuntimeError, ValueError):
                    try:
                        save_update_handoff(
                            self._data_directory,
                            self._version,
                            update.version,
                            launch_failed=True,
                        )
                    except OSError:
                        # Первая отметка всё равно защищает от повторного запуска.
                        pass
                    self._handoff_note = LAUNCH_ERROR
                    self._mark_update_failed(LAUNCH_ERROR)
                    return
                self.close()
        except Timeout:
            self._update_message(
                "Обновление готово. Дождёмся окончания обмена с весами."
            )
        except OSError:
            self._mark_update_failed(
                "Не удалось получить блокировку для установки обновления."
            )

    def _install_wait_reason(self, *, protect_retry: bool = True) -> str:
        if self.exchange.job is not None:
            return "идёт обмен с весами"
        if self.exchange.prepared_keys:
            return "выгрузка ждёт подтверждения"
        if self.settings_busy:
            return "выполняется операция в настройках"
        if self.journal.report_busy:
            return "готовится диагностический отчёт"
        if self.settings.dirty:
            return "в настройках есть несохранённые изменения"
        if QApplication.activeModalWidget() is not None:
            return "открыт диалог"
        retry = self.exchange.pending_retry()
        if (
            protect_retry
            and retry is not None
            and not (self._manual_install and retry == self._confirmed_retry_loss)
        ):
            return "доступен повтор выгрузки на весы с ошибками"
        if (
            not self._manual_install
            and self._auto_install_enabled()
            and self.pages.currentWidget() is self.settings
        ):
            return "открыт раздел «Настройки»"
        return ""

    def _mark_update_failed(self, message: str) -> None:
        if self._update is not None:
            self._failed_update = self._update.version
        self._downloaded_installer = None
        self._manual_install = False
        self._update_message(message)

    def open_update_release(self) -> None:
        url = self._update.url if self._update is not None else LATEST_RELEASE_URL
        if not QDesktopServices.openUrl(QUrl(url)):
            self.settings.set_update_status("Не удалось открыть браузер.")
            self.update_message.setText("Не удалось открыть браузер.")

    def navigate(self, index: int) -> None:
        if self.pages.currentIndex() == index:
            self._focus_section(index)
            return
        self.close_notice.hide()
        if self.pages.currentWidget() is self.settings:
            self.settings.leave()
        self.pages.setCurrentIndex(index)
        self.nav_buttons[index].setChecked(True)
        if index == 1:
            self.journal.reload()
        if index == 2:
            self.settings.open()
        self._focus_section(index)
        self._refresh_update_link()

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

    def open_settings_section(self, section: str) -> None:
        self.navigate(2)
        self.settings.open_section(section)

    def settings_busy_changed(self, busy: bool) -> None:
        self.settings_busy = busy
        self.close_notice.hide()
        self.nav_buttons[0].setEnabled(not busy)
        self.nav_buttons[1].setEnabled(not busy)
        self.nav_buttons[3].setEnabled(not busy)
        self._refresh_update_link()

    def exchange_busy_changed(self, busy: bool) -> None:
        self.close_notice.hide()
        self.nav_buttons[2].setEnabled(not busy)
        self._refresh_update_link()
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
            self._updates_closed = True
            self._update_timer.stop()
            self._background_update_timer.stop()
            self._install_timer.stop()
            self._update_executor.shutdown(wait=False)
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


def initialize_style(app: QApplication) -> None:
    app.setStyle("Fusion")
    app.setStyle(CheckBoxStyle())
    app.setFont(QFont("Segoe UI", 10))
    app.setWindowIcon(app_icon())
    theme = (_package_dir() / "theme.qss").read_text(encoding="utf-8")
    app.setStyleSheet(theme)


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
            storage = LocalSettings(directory)
            window = OperatorWindow(
                storage, History.try_open(directory / "history.sqlite3")
            )
            window.show()
            window.start_update_checks()
            return app.exec()
    except Timeout:
        return startup_error(app, "Программа уже открыта.")
    except (OSError, sqlite3.Error):
        return startup_error(app, "Не удалось открыть локальные данные приложения.")
