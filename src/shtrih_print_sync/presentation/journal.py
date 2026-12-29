"""Текст и подписи журнала для окна и сохранённых отчётов."""

from collections import Counter

from ..application.history import (
    OPERATION_ACTIONS,
    JournalEntry,
    JournalRun,
    RunSummary,
    device_identity,
    journal_time,
    run_summary,
)
from ..application.results import OutcomeStatus


def local_time(value: str) -> str:
    timestamp = journal_time(value)
    return timestamp.strftime("%d.%m.%Y %H:%M") if timestamp else "Дата неизвестна"


def first_line(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[0] if lines else ""


ACTION_LABELS = {
    "prepare": "Подготовка",
    "sync": "Выгрузка",
    "check": "Проверка",
}
ACTION_ORDER = ("prepare", "sync", "check")

STATUS_LABELS = {
    OutcomeStatus.SUCCESS: "Успешно",
    OutcomeStatus.PARTIAL: "Частично",
    OutcomeStatus.UNPROCESSED: "Остановлено",
    OutcomeStatus.ERROR: "Ошибка",
}
ENTRY_STATUS_LABELS = {
    OutcomeStatus.SUCCESS: "Успешно",
    OutcomeStatus.PARTIAL: "Частично",
    OutcomeStatus.UNPROCESSED: "Не обработано",
    OutcomeStatus.ERROR: "Ошибка",
}


def _status_label(status: int) -> str:
    try:
        return ENTRY_STATUS_LABELS[OutcomeStatus(status)]
    except ValueError:
        return f"Неизвестно ({status})"


def action_label(action: str) -> str:
    return ACTION_LABELS.get(action, action)


def status_text(summary: RunSummary) -> str:
    if summary.status is None:
        return "Нет данных"
    total = len(summary.effective)
    counts = summary.counts
    if summary.status == OutcomeStatus.ERROR:
        text = f"Ошибка · {counts.get(int(OutcomeStatus.ERROR), 0)} из {total}"
        extra = []
        for status in (OutcomeStatus.UNPROCESSED, OutcomeStatus.PARTIAL):
            count = counts.get(int(status), 0)
            if count:
                extra.append(f"{STATUS_LABELS[status].lower()} {count}")
        if extra:
            text += f" ({', '.join(extra)})"
        return text
    count = counts.get(int(summary.status), 0)
    if summary.status == OutcomeStatus.SUCCESS:
        if summary.prepared_only:
            return f"Подготовлено · {total}"
        return f"Успешно · {total}"
    return f"{STATUS_LABELS[summary.status]} · {count} из {total}"


def status_short(summary: RunSummary) -> str:
    if summary.status is None:
        return "Нет данных"
    total = len(summary.effective)
    if summary.status == OutcomeStatus.SUCCESS:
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
    return " · ".join(action_label(action) for action in actions) or "—"


def device_labels(run: JournalRun) -> dict[str, str]:
    """Device identity to a readable name, adding target for duplicate names."""
    devices: dict[str, JournalEntry] = {}
    for entry in run.entries:
        devices.setdefault(device_identity(entry), entry)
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
        f"{labels.get(device_identity(entry), entry.name)} — "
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


def run_text(run: JournalRun) -> str:
    summary = run_summary(run)
    labels = device_labels(run)
    lines = [
        f"Запуск: {local_time(run.started_at)}",
        f"Операции: {_run_action_text(run)}",
        f"Устройства: {len(labels)}",
        f"Итог: {status_text(summary)}",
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
        if action_entries:
            _append_attempts(lines, action_label(action), action_entries, labels)
    return "\n".join(lines)


def _append_attempts(
    lines: list[str], title: str, entries: list[JournalEntry], labels: dict[str, str]
) -> None:
    attempts: dict[int, list[JournalEntry]] = {}
    for entry in entries:
        attempts.setdefault(max(0, entry.attempt), []).append(entry)
    if initial := attempts.pop(0, []):
        lines.extend(("", f"{title} · основная попытка"))
        for entry in initial:
            _append_entry(lines, entry, labels)
    if attempts:
        lines.extend(("", f"{title} · повторы"))
        for attempt in sorted(attempts):
            lines.append(f"Повтор {attempt}")
            for entry in attempts[attempt]:
                _append_entry(lines, entry, labels)
