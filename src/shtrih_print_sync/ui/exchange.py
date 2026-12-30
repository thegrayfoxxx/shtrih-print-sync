"""Представление выгрузки и выполнение фоновых заданий."""

import asyncio
import sqlite3
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from queue import Empty, SimpleQueue
from threading import Event
from time import monotonic
from typing import Any

from filelock import Timeout
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
)
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QProgressBar,
    QPushButton,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..application.exchange_session import ExchangeSession
from ..application.results import (
    Action,
    HistoryAction,
    Outcome,
    OutcomeStatus,
    PreparationError,
    PreparationResult,
    ScaleProgress,
    catalog_status,
)
from ..domain.catalog import CatalogResult
from ..domain.settings import Scale, Settings
from ..infrastructure.diagnostics.trace import Trace
from ..infrastructure.jobs import (
    describe_error,
    prepare_upload,
    run_scales,
    unexpected_error,
)
from ..infrastructure.storage.config import parse_settings
from ..infrastructure.storage.history import History
from ..infrastructure.storage.local import LocalSettings
from ..infrastructure.storage.migrations import normalize_mappings
from ..presentation.formatting import (
    catalog_notes,
    profile_source_title,
    profile_title,
    warning_lines,
)
from ..presentation.journal import first_line, local_time
from .widgets.icons import glyph_icon, icon_button
from .widgets.operator import (
    ERROR_COLOR,
    OK_COLOR,
    PARTIAL_COLOR,
    RESULT_COLOR,
    ActionRow,
    announce,
    fit_page,
    label,
    page_layout,
    table,
)
from .widgets.report import ReportStack


def journal_target(key: str, scale: Scale) -> str:
    return f"{key}@{scale.host}:{scale.port}"


class ExchangePage(QWidget):
    busy_changed = Signal(bool)
    settings_requested = Signal(str)
    journal_requested = Signal(str)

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
        self.session = ExchangeSession(lambda: monotonic())
        self.rows: dict[str, int] = {}
        self.details_text: dict[str, str] = {}
        self.events: SimpleQueue[str | ScaleProgress | Outcome] = SimpleQueue()
        self.job: Future[Any] | None = None
        self.upload_stop: Event | None = None
        self._started_devices: set[str] = set()
        self.job_action = ""
        self.action: Action = "sync"
        self.history_failed = False
        self.loading = False
        self.updating = False
        self.setup_section: str | None = None

        page = page_layout(self, "Выгрузка", "")
        self._page_layout = page
        overview = QWidget()
        self.summary_button = icon_button("Подробности…", "view", "secondaryButton")
        self.reports = ReportStack(
            overview, "Подробности выгрузки", self.summary_button
        )
        page.addWidget(self.reports, 1)
        layout = QVBoxLayout(overview)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.write_summary = ""
        summary_row = QHBoxLayout()
        self.summary_label = label("", "subtitle")
        summary_row.addWidget(self.summary_label, 1)
        self.summary_button.clicked.connect(self.show_write_summary)
        self.reports.journal.clicked.connect(self._open_journal)
        self._report_key = ""
        summary_row.addWidget(self.summary_button)
        layout.addLayout(summary_row)
        self.upload_actions = ActionRow()
        controls = self.upload_actions.controls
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
        controls.addWidget(self.settings_button)
        controls.addStretch()
        self.settings_button.hide()
        layout.addWidget(self.upload_actions)

        self.selection_bar = ActionRow()
        selection = self.selection_bar.controls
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
        marks = QHBoxLayout()
        marks.addWidget(self.select_all_button)
        marks.addWidget(self.clear_selection_button)
        marks.addWidget(self.check_button)
        selection.addLayout(marks)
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
        self.pending_warning = QPushButton("Нет итога выгрузки. Требуется сверка…")
        self.pending_warning.clicked.connect(self._show_pending)
        layout.addWidget(self.pending_warning)
        self.pending: list[tuple[int, str, str, str, str]] = []
        if not self._refresh_pending():
            layout.addWidget(label("Не удалось проверить незавершённые выгрузки."))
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
        self.empty_space = QWidget()
        layout.addWidget(self.empty_space, 1)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.collect_results)
        self.reload_settings()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        fit_page(self._page_layout, self.height(), description=False)

    def _refresh_pending(self) -> bool:
        try:
            if self.history is not None:
                self.pending = self.history.pending_syncs()
        except sqlite3.Error:
            self.pending_warning.setVisible(bool(self.pending))
            return False
        self.pending_warning.setVisible(bool(self.pending))
        return True

    def _show_pending(self) -> None:
        if not self.pending or self.history is None:
            return
        shown = self.pending.copy()
        history = self.history

        def acknowledge():
            try:
                history.acknowledge_syncs([(row[0], row[1]) for row in shown])
            except sqlite3.Error:
                self.status.setText("Не удалось сохранить отметку в журнале.")
                return
            self._refresh_pending()

        self.reports.origin = self.pending_warning
        self.reports.ask(
            "Неизвестен результат выгрузки",
            "Перед повтором сверьте план и фактические ПЛУ. Отметка о прочтении не снимает блокировку автовыгрузки. Записи останутся в журнале.\n\n"
            + "\n".join(
                f"{local_time(date)} · {name} · {target}"
                for _, _, date, name, target in shown
            ),
            "Отметить прочитанным",
            acknowledge,
        )

    def reload_settings(self) -> None:
        self.loading = True
        try:
            self.scales.setRowCount(0)
            self.rows.clear()
            self.session.reset()
            self.details_text.clear()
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
                "Весы уже отмечены. Проверьте ассортимент и запустите выгрузку."
                if len(self.rows) == 1
                else f"Включено устройств: {len(self.rows)}. Отметьте нужные весы в первом столбце."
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
        return self.session.catalog(key)

    def upload_keys(self) -> list[str]:
        return self.session.eligible(self.selected_keys())

    def _retry_ready(self) -> list[str]:
        return self.session.eligible(self.selected_keys(), retry=True)

    def pending_retry(self) -> tuple[str, int] | None:
        return self.session.pending_retry()

    def update_buttons(self) -> None:
        busy = self.job is not None
        self.pending_warning.setEnabled(not busy)
        selected = self.selected_keys()
        ready_keys = self.upload_keys()
        retry_keys = self._retry_ready()
        ready = bool(ready_keys)
        retry = bool(retry_keys)
        confirm = ready and not busy
        stop = self.upload_stop
        can_stop = busy and stop is not None and len(self.session.active_keys) > 1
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
        self.retry_button.setVisible(bool(self.session.retry_keys) and not ready)
        self.retry_button.setText(f"Повторить выгрузку ({len(retry_keys)})")
        self.check_button.setVisible(bool(self.rows) and not ready)
        self.scales.setVisible(bool(self.rows))
        self.empty_space.setVisible(not self.rows)
        self.selection_bar.setVisible(bool(self.rows) and not confirm)
        groups_available = self.scale_group.count() > 1
        self.selection_label.setVisible(True)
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
        if summary and self.session.snapshot_read_at is not None:
            read_at = self.session.snapshot_read_at.astimezone().strftime("%H:%M")
            summary += f" Цены из 1С на {read_at}."
        self.summary_label.setText(summary)
        self.summary_label.setVisible(bool(summary))
        self.upload_actions.reflow()
        self.selection_bar.reflow()
        self.show_details()

    def show_write_summary(self) -> None:
        detail = self._selected_detail()
        if not (self.write_summary or detail):
            return
        self.reports.title.setText("Подробности выгрузки")
        self.reports.origin = self.summary_button
        selected = self.scales.selectedItems()
        item = self.scales.item(selected[0].row(), 3) if detail and selected else None
        self._report_key = (item.data(Qt.ItemDataRole.UserRole) or "") if item else ""
        self.reports.journal.setVisible(bool(self._report_key))
        self.reports.show_report(
            "\n\n".join(section for section in (self.write_summary, detail) if section)
        )

    def _open_journal(self):
        if self._report_key and self.reports.journal.isVisible() and self.job is None:
            self.journal_requested.emit(self._report_key)

    def _write_summary_text(
        self, ready_keys: list[str], retry_keys: list[str], selected: list[str]
    ) -> str:
        settings = self.settings
        prepared = self.session.prepared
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
        if self.session.prepared_keys:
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
        if self.session.prepared_keys:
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
        if self.session.prepared_keys:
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
        self.session.reset()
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
        if self.job is None and self.session.prepared_keys:
            self.invalidate_prepare("Выгрузка отменена. Данные на весах не изменены.")

    def upload(self) -> None:
        """Прочитать свежие данные либо подтвердить показанную частичную выгрузку."""
        if self.job is not None:
            return
        if self.session.prepared_keys:
            if self.session.expired():
                self._offer_fresh_group()
            else:
                self._start_upload(self.upload_keys())
        else:
            self._start_prepare()

    def _start_prepare(self, keys: list[str] | None = None) -> None:
        settings = self.settings
        if settings is None or self.job is not None:
            return
        if keys is None:
            keys = self.selected_keys()
        if not keys:
            return
        self.session.begin(keys)
        self.history_failed = False
        self.reset_results()
        self.job_action = "prepare"
        self.action = "sync"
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
        if self.session.expired():
            self._offer_fresh_group()
            return
        self.history_failed = False
        self._start_upload(self._retry_ready(), retry=True)

    def _offer_fresh_group(self) -> None:
        settings = self.settings
        if settings is None:
            return
        keys = self.session.snapshot_keys.copy()

        def prepare():
            if (
                self.job is not None
                or self.settings is not settings
                or keys != self.session.snapshot_keys
            ):
                return
            self.scale_group.setCurrentIndex(0)
            self._replace_checked(set(keys))
            self._start_prepare(keys)

        self.reports.origin = self.retry_button
        self.reports.ask(
            "Цены устарели",
            "Заново прочитать цены из 1С и обновить всю исходную группу?\n\n"
            + "\n".join(settings.scales[key].name for key in keys),
            "Обновить всю группу",
            prepare,
        )

    def _start_upload(
        self, keys: list[str], *, continuing: bool = False, retry: bool = False
    ) -> None:
        settings = self.settings
        if (
            settings is None
            or self.job is not None
            or self.session.prepared is None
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
        if not self.session.start_upload(keys, retry=retry):
            return
        self.job_action = "upload"
        self.action = "sync"
        self.scales.clearSelection()
        for key in keys:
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
        history = self.history
        run_id = self.session.upload_run_id
        attempt = self.session.upload_attempt
        # Only the worker writes this set; the UI reads it after the job ends.
        started: set[str] = set()
        self._started_devices = started

        def mark_started(key: str) -> None:
            if history is None:
                started.add(key)
                return
            assert run_id is not None
            scale = settings.scales[key]
            try:
                history.begin_sync(
                    journal_target(key, scale), scale.name, run_id, attempt
                )
            except (sqlite3.Error, OSError):
                raise ValueError(
                    "Не удалось записать начало выгрузки в журнал. Данные не отправлены."
                ) from None
            started.add(key)

        self.job = self.executor.submit(
            run_scales,
            settings,
            keys,
            "sync",
            self.storage.get_secret,
            self.events.put,
            self.events.put,
            prepared=self.session.prepared,
            diagnostics_directory=self.storage.path.parent,
            on_scale_progress=self.events.put,
            stop_requested=stop.is_set,
            before_upload=mark_started,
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
        self.session.begin_check(keys)
        self.history_failed = False
        self.scales.clearSelection()
        for key in keys:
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
                    if self.session.expired():
                        self.status.setText(
                            "Подготовка заняла слишком много времени. Получите цены заново."
                        )
                    else:
                        self._start_upload(self.upload_keys(), continuing=True)
                        if self.job is not None:
                            return
            elif action == "upload":
                self.finish_upload()
            else:
                self.finish_check()
        self.update_buttons()
        self.busy_changed.emit(False)

    def fail_job(self, message: str) -> None:
        if self.job_action == "prepare":
            for key in self.session.active_keys:
                self.set_result(key, f"Ошибка подготовки · {message}", ERROR_COLOR)
                self._record_failure("prepare", key, message)
            self.session.reset()
            self.status.setText(f"Подготовка не выполнена. {message}")
            announce(self.status, self.status.text())
            return
        unknown = self.mark_unfinished(message)
        if self.job_action == "upload":
            self.session.finish_upload()
            remedy = (
                "Итог неизвестен. Перед повтором сверьте план и ПЛУ на весах."
                if unknown
                else "Повторите на весах с ошибками или запустите новую выгрузку."
            )
            self.status.setText(f"Выгрузка прервана. {message} {remedy}")
        else:
            self.session.finish_check()
            self.status.setText(f"Проверка прервана. {message}")
        announce(self.status, self.status.text())

    def mark_unfinished(self, message: str = "Операция не вернула результат.") -> bool:
        unknown = False
        for key in self.session.active_keys:
            if key not in (
                self.session.checks if self.action == "check" else self.session.outcomes
            ):
                if self.action == "sync" and key in self._started_devices:
                    assert self.settings is not None
                    unknown = True
                    detail = f"Итог неизвестен. Требуется сверка. {message}"
                    self.set_result(key, "Требуется сверка", ERROR_COLOR, detail=detail)
                    name = self.settings.scales[key].name
                    self.session.record(
                        Outcome(key, name, OutcomeStatus.ERROR, detail), retryable=False
                    )
                    # A synthetic failure must not replace the durable start marker.
                    continue
                self.set_result(key, "Не выполнено", ERROR_COLOR, detail=message)
                self._record_failure(self.action, key, message)
        if unknown or self.history_failed:
            self._refresh_pending()
        return unknown

    def _record_failure(self, action: HistoryAction, key: str, message: str) -> None:
        assert self.settings is not None
        scale = self.settings.scales[key]
        failure = Outcome(key, scale.name, OutcomeStatus.ERROR, message)
        if action != "prepare":
            self.session.record(failure, check=action == "check")
        self.record_outcome(action, failure, journal_target(key, scale))

    def finish_prepare(
        self, prepared: dict[str, PreparationResult], reference: str
    ) -> bool:
        settings = self.settings
        if settings is None:
            return False
        automatic = self.session.complete(
            prepared,
            {key: scale.profile for key, scale in settings.scales.items()},
            {key: profile.source_id for key, profile in settings.profiles.items()},
        )
        for key in self.session.active_keys:
            profile = settings.scales[key].profile
            result = self.session.catalog(key)
            assert result is not None
            if isinstance(result, PreparationError):
                detail = result.message
                self.set_result(
                    key,
                    f"Ошибка подготовки · {first_line(detail)}",
                    ERROR_COLOR,
                    detail=detail,
                )
            else:
                message = f"Подготовлено · {len(result.products)} товаров"
                if result.skipped:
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
        if not self.session.prepared_keys:
            self.status.setText("Подготовка не удалась. Исправьте ошибки и повторите.")
            announce(self.status, self.status.text())
            row = self._first_row(self._failed_keys())
            if row is not None:
                self.scales.selectRow(row)
            return False
        if not automatic:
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
            for key in self.session.active_keys
            if isinstance(self.session.catalog(key), PreparationError)
        ]

    def _first_row(self, keys: list[str]) -> int | None:
        for key in keys:
            row = self.rows.get(key)
            if row is not None:
                return row
        return None

    def finish_upload(self) -> None:
        unknown = self.mark_unfinished()
        delivered = [
            outcome
            for key in self.session.active_keys
            if (outcome := self.session.outcomes.get(key)) is not None and outcome.ok
        ]
        partial = sum(outcome.partial for outcome in delivered)
        unprocessed = sum(
            self.session.outcomes[key].unprocessed
            for key in self.session.active_keys
            if key in self.session.outcomes
        )
        ok = len(delivered) - partial
        journal = " Журнал недоступен." if self.history_failed else ""
        excluded = len(self.session.prepared_keys) - len(self.session.active_keys)
        failed = len(self.session.active_keys) - len(delivered) - unprocessed
        summary = (
            f"Выгрузка: полностью — {ok}, частично — {partial}, ошибок — {failed}."
        )
        if excluded > 0:
            summary += f" Не подготовлено: {excluded}."
        if unprocessed:
            summary += f" Выгрузка остановлена. Не обработано: {unprocessed}."
        if unknown:
            self.status.setText(
                f"{summary} Есть неизвестные итоги. Требуется сверка.{journal}"
            )
        elif self.session.retry_keys:
            self.status.setText(
                f"{summary} Повторите на отмеченных весах с ошибками "
                f"или запустите новую выгрузку.{journal}"
            )
        else:
            self.status.setText(summary + journal)
        announce(self.status, self.status.text())
        self.session.finish_upload()

    def _set_last_success(self, row: int, value: str | None) -> None:
        timestamp = local_time(value) if value else "—"
        item = QTableWidgetItem(timestamp.split(" ", 1)[0])
        item.setToolTip(timestamp)
        self.scales.setItem(row, 4, item)

    def finish_check(self) -> None:
        self.mark_unfinished()
        self.session.finish_check()
        ok = sum(
            1
            for key in self.session.active_keys
            if key in self.session.checks and self.session.checks[key].ok
        )
        journal = " Журнал недоступен." if self.history_failed else ""
        self.status.setText(
            f"Проверка связи: успешно на {ok} из {len(self.session.active_keys)} устройств."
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
        if not self.session.record(outcome, check=self.action == "check"):
            return
        target = journal_target(key, self.settings.scales[key])
        if self.action == "sync":
            if outcome.ok and not outcome.partial:
                now = datetime.now(UTC).isoformat(timespec="seconds")
                self.last_success[target] = now
                self._set_last_success(self.rows[key], now)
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
        run_id = (
            self.session.check_run_id
            if action == "check"
            else self.session.upload_run_id
        )
        attempt = self.session.upload_attempt if action == "sync" else 0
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
            if (
                run_id
                and outcome.key in self.rows
                and (not outcome.ok or outcome.partial)
            ):
                item = self.scales.item(self.rows[outcome.key], 3)
                if item is not None:
                    item.setData(Qt.ItemDataRole.UserRole, f"run:{run_id}")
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
            self.job is None and bool(self.write_summary or self._selected_detail())
        )

    def open_settings(self) -> None:
        self.settings_requested.emit(self.setup_section or "source")
