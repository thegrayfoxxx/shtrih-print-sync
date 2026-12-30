"""Группированный журнал выгрузок и проверок связи."""

import sqlite3
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from tempfile import NamedTemporaryFile

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QCloseEvent, QColor
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QSplitter,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..application.history import (
    JournalEntry,
    JournalRun,
    RunSummary,
    run_summary,
)
from ..application.results import OutcomeStatus
from ..infrastructure.diagnostics.trace import MIB, resolve_reports
from ..infrastructure.storage.history import History
from ..presentation.journal import (
    action_label,
    device_labels,
    first_line,
    local_time,
    run_text,
    status_short,
    status_text,
)
from .widgets.icons import glyph_icon, icon_button
from .widgets.operator import fit_page, label, page_layout, table

CLIPBOARD_LIMIT = 5 * MIB
OK_COLOR = QColor("#457B6D")
ERROR_COLOR = QColor("#A84E44")
PARTIAL_COLOR = QColor("#825C23")
STOPPED_COLOR = QColor("#6E6053")

STATUS_COLORS = {
    OutcomeStatus.SUCCESS: OK_COLOR,
    OutcomeStatus.PARTIAL: PARTIAL_COLOR,
    OutcomeStatus.UNPROCESSED: STOPPED_COLOR,
    OutcomeStatus.ERROR: ERROR_COLOR,
}
STATUS_FILTERS = (
    ("", "Все итоги"),
    ("error", "Ошибка"),
    ("stopped", "Остановлено"),
    ("partial", "Частично"),
    ("success", "Успешно"),
)
STATUS_CODES = {
    "success": OutcomeStatus.SUCCESS,
    "partial": OutcomeStatus.PARTIAL,
    "stopped": OutcomeStatus.UNPROCESSED,
    "error": OutcomeStatus.ERROR,
}
OPERATION_FILTERS = (
    ("", "Все операции"),
    ("sync", "Выгрузка"),
    ("check", "Проверка"),
    ("prepare", "Подготовка"),
)


def _status_color(status: int) -> QColor:
    try:
        return STATUS_COLORS[OutcomeStatus(status)]
    except (KeyError, ValueError):
        return STOPPED_COLOR


def _diagnostic_references(run: JournalRun) -> list[str]:
    return list(
        dict.fromkeys(
            ref for entry in run.entries if (ref := entry.diagnostics.strip())
        )
    )


def _build_report(directory: Path, run: JournalRun) -> bytes:
    summary = run_text(run)
    references = _diagnostic_references(run)
    reports = []
    if references:
        try:
            resolved = resolve_reports(directory, references)
        except Exception:
            reports.append(
                "Не удалось прочитать техническую диагностику. Сводка сохранена."
            )
        else:
            reports = list(
                dict.fromkeys(
                    resolved.get(ref)
                    or "Отчёт недоступен: срок хранения истёк или файлы диагностики удалены."
                    for ref in references
                )
            )
    details = (
        "\n\n".join(reports) or "Технические отчёты для этого запуска не сохранены."
    )
    return f"{summary}\n\nДиагностика\n{details}".encode()


def _save_report(path: Path, data: bytes) -> None:
    file = NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(file.name)
    try:
        with file:
            file.write(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class JournalPage(QWidget):
    def __init__(self, history: History | None):
        super().__init__()
        self.history = history
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="journal")
        self._report_job: Future[bytes | None] | None = None
        self._report_timer = QTimer(self)
        self._report_timer.timeout.connect(self._collect_report)
        self._closed = False
        self._runs: list[JournalRun] = []
        self._visible_runs: list[JournalRun] = []
        self._selected_run: JournalRun | None = None
        self._empty_message = "Операций пока нет."
        layout = page_layout(self, "Журнал", "Последние выгрузки и проверки связи")
        self._page_layout = layout

        filters = QHBoxLayout()
        filters.setSpacing(8)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Поиск по весам и сообщениям")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.apply_filters)
        filters.addWidget(self.search, 1)
        self.status_filter = QComboBox()
        for code, text in STATUS_FILTERS:
            self.status_filter.addItem(text, code)
        self.status_filter.setMinimumWidth(128)
        self.status_filter.currentIndexChanged.connect(self.apply_filters)
        filters.addWidget(self.status_filter)
        self.operation_filter = QComboBox()
        for code, text in OPERATION_FILTERS:
            self.operation_filter.addItem(text, code)
        self.operation_filter.setMinimumWidth(140)
        self.operation_filter.currentIndexChanged.connect(self.apply_filters)
        filters.addWidget(self.operation_filter)
        layout.addLayout(filters)
        self.restore_filters = icon_button(
            "Вернуться к фильтрам", "back", "secondaryButton"
        )
        self.restore_filters.hide()
        self.restore_filters.clicked.connect(self.apply_filters)
        layout.addWidget(self.restore_filters)

        body = QSplitter(Qt.Orientation.Horizontal)
        self.entries = table(["Дата и весы", "Итог"], 0)
        self.entries.verticalHeader().setDefaultSectionSize(46)
        self.entries.setColumnWidth(1, 118)
        self.entries.horizontalHeader().setMinimumSectionSize(40)
        self.entries.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.entries.setMinimumWidth(250)
        self.entries.itemSelectionChanged.connect(self.show_entry)
        body.addWidget(self.entries)
        side = QWidget()
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(6)
        side_layout.addWidget(label("Подробности", "subtitle"))
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setPlaceholderText("Выберите запуск, чтобы увидеть подробности.")
        self.details.setMinimumWidth(200)
        side_layout.addWidget(self.details, 1)
        self.copy_report = icon_button(
            "Скопировать диагностику", "copy", "secondaryButton"
        )
        self.copy_report.setEnabled(False)
        self.copy_report.clicked.connect(self.copy_diagnostics)
        self.report_hint = label(
            "Отчёт включает сводку и диагностику всех попыток. "
            "Перед отправкой удалите из копии адреса, названия товаров и цены."
        )
        self.report_hint.setWordWrap(True)
        side_layout.addWidget(self.report_hint)
        self.report_status = label("")
        self.report_status.setWordWrap(True)
        side_layout.addWidget(self.report_status)
        side_layout.addWidget(self.copy_report)
        body.addWidget(side)
        body.setStretchFactor(0, 3)
        body.setStretchFactor(1, 2)
        body.setSizes([300, 200])
        body.setCollapsible(0, False)
        body.setCollapsible(1, False)
        layout.addWidget(body, 1)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        fit_page(self._page_layout, self.height())

    def reload(self) -> None:
        self._runs = []
        self._visible_runs = []
        self._empty_message = "Операций пока нет."
        if self.history is None:
            self._empty_message = (
                "Журнал недоступен. Выгрузка работает, исходный файл журнала сохранён."
            )
            self.apply_filters()
            return
        try:
            self._runs = self.history.recent_runs()
        except sqlite3.Error:
            self._empty_message = "Не удалось прочитать журнал."
            self.apply_filters()
            return
        self.apply_filters()

    def open_run(self, key: str):
        match = next((run for run in self._runs if run.run_key == key), None)
        if match is not None and match in self._visible_runs:
            self.entries.selectRow(self._visible_runs.index(match))
        else:
            self.restore_filters.show()
            self._visible_runs = [match] if match else []
            self._fill_entries()
            if match:
                self.entries.selectRow(0)
            else:
                self._selected_run = None
                self.copy_report.setEnabled(False)
                self.details.setPlainText(
                    self._empty_message
                    if not self._runs
                    else "Этого запуска уже нет в последних записях."
                )
        if match:
            self.entries.setFocus()
        else:
            self.restore_filters.setFocus()

    def apply_filters(self, *_: object) -> None:
        self.restore_filters.hide()
        needle = self.search.text().strip().casefold()
        status_code = self.status_filter.currentData()
        operation = self.operation_filter.currentData()
        visible = []
        for run in self._runs:
            if status_code:
                summary = run_summary(run)
                if summary.status != STATUS_CODES[status_code]:
                    continue
            if operation and not any(
                entry.action == operation for entry in run.entries
            ):
                continue
            if needle and not any(
                needle in self._entry_haystack(entry) for entry in run.entries
            ):
                continue
            visible.append(run)
        previous = self._selected_run
        self._visible_runs = visible
        self._fill_entries()
        if visible:
            previous_key = previous.run_key if previous else None
            row = next(
                (i for i, run in enumerate(visible) if run.run_key == previous_key), 0
            )
            self.entries.selectRow(row)
            self.show_entry()
        else:
            self.entries.clearSelection()
            self._selected_run = None
            self.copy_report.setEnabled(False)
            if self._runs:
                self.details.setPlainText("По выбранным условиям записей нет.")
            else:
                self.details.setPlainText(self._empty_message)

    @staticmethod
    def _entry_haystack(entry: JournalEntry) -> str:
        return "\n".join(
            (
                entry.name,
                entry.source_title,
                entry.assortment_title,
                entry.message,
                entry.action,
                action_label(entry.action),
            )
        ).casefold()

    def _fill_entries(self) -> None:
        self.entries.blockSignals(True)
        self.entries.setRowCount(0)
        for run in self._visible_runs:
            row = self.entries.rowCount()
            self.entries.insertRow(row)
            summary = run_summary(run)
            labels = device_labels(run)
            names = list(labels.values())
            if not names:
                device_text = "—"
            elif len(names) == 1:
                device_text = names[0]
            elif len(names) == 2:
                device_text = ", ".join(names)
            else:
                device_text = f"{names[0]} и ещё {len(names) - 1}"
            date_device = QTableWidgetItem(
                f"{local_time(run.started_at)}\n{device_text}"
            )
            date_device.setToolTip(
                "\n".join((local_time(run.started_at), *labels.values()))
            )
            self.entries.setItem(row, 0, date_device)
            result = QTableWidgetItem(status_short(summary))
            color = (
                _status_color(summary.status)
                if summary.status is not None
                else STOPPED_COLOR
            )
            result.setForeground(color)
            result.setToolTip(self._run_tooltip(summary))
            if summary.status == OutcomeStatus.SUCCESS:
                result.setIcon(glyph_icon("success"))
            elif summary.status == OutcomeStatus.ERROR:
                result.setIcon(glyph_icon("error", ERROR_COLOR.name()))
            elif summary.status == OutcomeStatus.UNPROCESSED:
                result.setIcon(glyph_icon("close", STOPPED_COLOR.name()))
            elif summary.status == OutcomeStatus.PARTIAL:
                result.setIcon(glyph_icon("later", PARTIAL_COLOR.name()))
            self.entries.setItem(row, 1, result)
        self.entries.blockSignals(False)

    @staticmethod
    def _run_tooltip(summary: RunSummary) -> str:
        lines = [status_text(summary)]
        for entry in summary.effective:
            message = first_line(entry.message)
            if message:
                lines.append(f"{entry.name}: {message}")
        return "\n".join(lines)

    def _selected(self) -> JournalRun | None:
        selected = self.entries.selectedItems()
        if not selected:
            return None
        row = selected[0].row()
        if 0 <= row < len(self._visible_runs):
            return self._visible_runs[row]
        return None

    def show_entry(self) -> None:
        run = self._selected()
        self._selected_run = run
        if run is None:
            self.copy_report.setEnabled(False)
            return
        text = run_text(run)
        if _diagnostic_references(run):
            text += (
                "\n\nДиагностика: технические отчёты будут добавлены при копировании."
            )
        self.details.setPlainText(text)
        self._update_copy_button()

    @property
    def report_busy(self) -> bool:
        return self._report_job is not None

    def _update_copy_button(self) -> None:
        self.copy_report.setEnabled(
            not self._closed
            and not self.report_busy
            and self.history is not None
            and self._selected_run is not None
            and bool(self._selected_run.entries)
        )

    def copy_diagnostics(self) -> None:
        run = self._selected_run
        if self._closed or self.report_busy or run is None or self.history is None:
            return
        self._report_job = self._executor.submit(
            _build_report, self.history.path.parent, run
        )
        self._update_copy_button()
        self.report_status.setText("Собираем диагностику…")
        self._report_timer.start(30)

    def _collect_report(self) -> None:
        job = self._report_job
        if job is None or not job.done():
            return
        self._report_timer.stop()
        try:
            data = job.result()
            if data is None:
                status = "Полный отчёт сохранён в файл."
            elif len(data) <= CLIPBOARD_LIMIT:
                QApplication.clipboard().setText(data.decode("utf-8"))
                status = "Диагностика скопирована."
            else:
                filename, _ = QFileDialog.getSaveFileName(
                    self,
                    "Отчёт больше 5 МиБ. Сохранить полностью?",
                    "diagnostics.txt",
                    "Текст (*.txt)",
                )
                if self._closed:
                    return
                if filename:
                    self._report_job = self._executor.submit(
                        _save_report, Path(filename), data
                    )
                    self.report_status.setText("Сохраняем полный отчёт…")
                    self._report_timer.start()
                    return
                status = "Сохранение отменено. Буфер обмена не изменён."
        except Exception:
            status = "Не удалось подготовить или сохранить отчёт. Повторите попытку."
        self._report_job = None
        self.report_status.setText(status)
        self._update_copy_button()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._closed = True
        self._report_timer.stop()
        self._report_job = None
        self._executor.shutdown(wait=False, cancel_futures=True)
        super().closeEvent(event)
