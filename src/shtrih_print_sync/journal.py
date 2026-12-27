"""Группированный журнал выгрузок и проверок связи."""

import sqlite3
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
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

from .diagnostics import MIB, resolve_reports
from .icons import glyph_icon, icon_button
from .local import History, HistoryStatus, JournalEntry, JournalRun
from .operator_widgets import first_line, label, local_time, page_layout, table

CLIPBOARD_LIMIT = 5 * MIB
OK_COLOR = QColor("#457B6D")
ERROR_COLOR = QColor("#A84E44")
PARTIAL_COLOR = QColor("#825C23")
STOPPED_COLOR = QColor("#6E6053")

ACTION_LABELS = {
    "prepare": "Подготовка",
    "sync": "Выгрузка",
    "check": "Проверка",
}
ACTION_ORDER = ("prepare", "sync", "check")
OPERATION_ACTIONS = ("sync", "check")
STATUS_LABELS = {
    HistoryStatus.SUCCESS: "Успешно",
    HistoryStatus.PARTIAL: "Частично",
    HistoryStatus.UNPROCESSED: "Остановлено",
    HistoryStatus.ERROR: "Ошибка",
}
ENTRY_STATUS_LABELS = {
    HistoryStatus.SUCCESS: "Успешно",
    HistoryStatus.PARTIAL: "Частично",
    HistoryStatus.UNPROCESSED: "Не обработано",
    HistoryStatus.ERROR: "Ошибка",
}
STATUS_COLORS = {
    HistoryStatus.SUCCESS: OK_COLOR,
    HistoryStatus.PARTIAL: PARTIAL_COLOR,
    HistoryStatus.UNPROCESSED: STOPPED_COLOR,
    HistoryStatus.ERROR: ERROR_COLOR,
}
STATUS_FILTERS = (
    ("", "Все итоги"),
    ("error", "Ошибка"),
    ("stopped", "Остановлено"),
    ("partial", "Частично"),
    ("success", "Успешно"),
)
STATUS_CODES = {
    "success": HistoryStatus.SUCCESS,
    "partial": HistoryStatus.PARTIAL,
    "stopped": HistoryStatus.UNPROCESSED,
    "error": HistoryStatus.ERROR,
}
OPERATION_FILTERS = (
    ("", "Все операции"),
    ("sync", "Выгрузка"),
    ("check", "Проверка"),
    ("prepare", "Подготовка"),
)


@dataclass(frozen=True)
class _RunSummary:
    effective: tuple[JournalEntry, ...]
    counts: dict[int, int]
    status: HistoryStatus | None
    prepared_only: bool


def _identity(entry: JournalEntry) -> str:
    return entry.target or entry.name


def _status_label(status: int) -> str:
    try:
        return ENTRY_STATUS_LABELS[HistoryStatus(status)]
    except ValueError:
        return f"Неизвестно ({status})"


def _status_color(status: int) -> QColor:
    try:
        return STATUS_COLORS[HistoryStatus(status)]
    except (KeyError, ValueError):
        return STOPPED_COLOR


def _action_label(action: str) -> str:
    return ACTION_LABELS.get(action, action)


def _run_summary(run: JournalRun) -> _RunSummary:
    operation_entries = tuple(
        entry for entry in run.entries if entry.action in OPERATION_ACTIONS
    )
    operation_targets = {_identity(entry) for entry in operation_entries}
    if operation_entries:
        # Keep a preparation failure for a device that never produced a sync or
        # check result. A later operation result remains the effective one.
        source = [
            entry
            for entry in run.entries
            if entry.action in OPERATION_ACTIONS
            or (entry.action == "prepare" and _identity(entry) not in operation_targets)
        ]
    else:
        source = list(run.entries)
    latest: dict[str, JournalEntry] = {}
    order: list[str] = []
    for entry in source:
        identity = _identity(entry)
        if identity not in latest:
            order.append(identity)
        latest[identity] = entry
    effective = tuple(latest[identity] for identity in order)
    counts = Counter(entry.status for entry in effective)
    status = next(
        (
            candidate
            for candidate in (
                HistoryStatus.ERROR,
                HistoryStatus.UNPROCESSED,
                HistoryStatus.PARTIAL,
                HistoryStatus.SUCCESS,
            )
            if counts[int(candidate)]
        ),
        None,
    )
    prepared_only = not operation_entries and any(
        entry.action == "prepare" for entry in run.entries
    )
    return _RunSummary(effective, dict(counts), status, prepared_only)


def _status_text(summary: _RunSummary) -> str:
    if summary.status is None:
        return "Нет данных"
    total = len(summary.effective)
    counts = summary.counts
    if summary.status == HistoryStatus.ERROR:
        text = f"Ошибка · {counts.get(int(HistoryStatus.ERROR), 0)} из {total}"
        extra = []
        for status in (HistoryStatus.UNPROCESSED, HistoryStatus.PARTIAL):
            count = counts.get(int(status), 0)
            if count:
                extra.append(f"{STATUS_LABELS[status].lower()} {count}")
        if extra:
            text += f" ({', '.join(extra)})"
        return text
    count = counts.get(int(summary.status), 0)
    if summary.status == HistoryStatus.SUCCESS:
        if summary.prepared_only:
            return f"Подготовлено · {total}"
        return f"Успешно · {total}"
    return f"{STATUS_LABELS[summary.status]} · {count} из {total}"


def _status_short(summary: _RunSummary) -> str:
    if summary.status is None:
        return "Нет данных"
    total = len(summary.effective)
    if summary.status == HistoryStatus.SUCCESS:
        if summary.prepared_only:
            return f"Подготовлено · {total}"
        return f"Успешно · {total}"
    count = summary.counts.get(int(summary.status), 0)
    return f"{STATUS_LABELS[summary.status]} · {count}/{total}"


def _run_actions(run: JournalRun) -> list[str]:
    present = {entry.action for entry in run.entries}
    ordered = [action for action in ACTION_ORDER if action in present]
    ordered.extend(sorted(present.difference(ACTION_ORDER)))
    return ordered


def _run_action_text(run: JournalRun) -> str:
    actions = _run_actions(run)
    return " · ".join(_action_label(action) for action in actions) or "—"


def _device_labels(run: JournalRun) -> dict[str, str]:
    """Device identity to a readable name, adding target for duplicate names."""
    devices: dict[str, JournalEntry] = {}
    for entry in run.entries:
        devices.setdefault(_identity(entry), entry)
    names = Counter(entry.name for entry in devices.values())
    labels = {}
    for identity, entry in devices.items():
        if names[entry.name] > 1 and entry.target:
            labels[identity] = f"{entry.name} ({entry.target})"
        else:
            labels[identity] = entry.name
    return labels


def _entry_title(
    entry: JournalEntry, labels: dict[str, str], *, include_attempt: bool = False
) -> str:
    title = (
        f"{local_time(entry.completed_at)} · "
        f"{labels.get(_identity(entry), entry.name)} — "
        f"{_status_label(entry.status)}"
    )
    if include_attempt and entry.attempt > 0:
        title += f" · повтор {entry.attempt}"
    return title


def _entry_snapshot(entry: JournalEntry) -> str:
    parts = []
    if source_title := entry.source_title.strip():
        parts.append(f"Источник 1С: {source_title}")
    if assortment_title := entry.assortment_title.strip():
        parts.append(f"Ассортимент: {assortment_title}")
    return " · ".join(parts)


def _append_entry(
    lines: list[str],
    entry: JournalEntry,
    labels: dict[str, str],
    *,
    include_attempt: bool = False,
) -> None:
    lines.append("• " + _entry_title(entry, labels, include_attempt=include_attempt))
    snapshot = _entry_snapshot(entry)
    if snapshot:
        lines.append(f"  {snapshot}")
    message = entry.message.strip()
    if message:
        lines.append(f"  {message}")


def _run_text(run: JournalRun) -> str:
    summary = _run_summary(run)
    labels = _device_labels(run)
    lines = [
        f"Запуск: {local_time(run.started_at)}",
        f"Операции: {_run_action_text(run)}",
        f"Устройства: {len(labels)}",
        f"Итог: {_status_text(summary)}",
    ]
    if summary.effective:
        lines.extend(("", "Сводка по устройствам"))
        for entry in summary.effective:
            _append_entry(lines, entry, labels, include_attempt=True)

    preparation = [entry for entry in run.entries if entry.action == "prepare"]
    if preparation:
        lines.extend(("", "Подготовка"))
        for entry in preparation:
            _append_entry(lines, entry, labels)

    for action in OPERATION_ACTIONS:
        action_entries = [entry for entry in run.entries if entry.action == action]
        if not action_entries:
            continue
        action_label = _action_label(action)
        initial = [entry for entry in action_entries if entry.attempt <= 0]
        retries = [entry for entry in action_entries if entry.attempt > 0]
        if initial:
            lines.extend(("", f"{action_label} · основная попытка"))
            for entry in initial:
                _append_entry(lines, entry, labels)
        if retries:
            lines.extend(("", f"{action_label} · повторы"))
            for attempt in sorted({entry.attempt for entry in retries}):
                lines.append(f"Повтор {attempt}")
                for entry in retries:
                    if entry.attempt == attempt:
                        _append_entry(lines, entry, labels)
    return "\n".join(lines)


def _diagnostic_references(run: JournalRun) -> list[str]:
    return list(
        dict.fromkeys(
            ref for entry in run.entries if (ref := entry.diagnostics.strip())
        )
    )


def _build_report(directory: Path, run: JournalRun) -> bytes:
    summary = _run_text(run)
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

    def reload(self) -> None:
        self._runs = []
        self._visible_runs = []
        self._selected_run = None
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

    def apply_filters(self, *_: object) -> None:
        needle = self.search.text().strip().casefold()
        status_code = self.status_filter.currentData()
        operation = self.operation_filter.currentData()
        visible = []
        for run in self._runs:
            if status_code:
                summary = _run_summary(run)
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
        self._visible_runs = visible
        self._fill_entries()
        if visible:
            self.entries.selectRow(0)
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
                _action_label(entry.action),
            )
        ).casefold()

    def _fill_entries(self) -> None:
        self.entries.blockSignals(True)
        self.entries.setRowCount(0)
        for run in self._visible_runs:
            row = self.entries.rowCount()
            self.entries.insertRow(row)
            summary = _run_summary(run)
            labels = _device_labels(run)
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
            result = QTableWidgetItem(_status_short(summary))
            color = (
                _status_color(summary.status)
                if summary.status is not None
                else STOPPED_COLOR
            )
            result.setForeground(color)
            result.setToolTip(self._run_tooltip(summary))
            if summary.status == HistoryStatus.SUCCESS:
                result.setIcon(glyph_icon("success"))
            elif summary.status == HistoryStatus.ERROR:
                result.setIcon(glyph_icon("error", ERROR_COLOR.name()))
            elif summary.status == HistoryStatus.UNPROCESSED:
                result.setIcon(glyph_icon("close", STOPPED_COLOR.name()))
            elif summary.status == HistoryStatus.PARTIAL:
                result.setIcon(glyph_icon("later", PARTIAL_COLOR.name()))
            self.entries.setItem(row, 1, result)
        self.entries.blockSignals(False)

    @staticmethod
    def _run_tooltip(summary: _RunSummary) -> str:
        lines = [_status_text(summary)]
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
        text = _run_text(run)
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
