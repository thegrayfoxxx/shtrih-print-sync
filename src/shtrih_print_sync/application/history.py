"""Записи и запуски журнала операций."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from .results import OutcomeStatus


def journal_time(value: str) -> datetime | None:
    """Разобрать время одной записи, не меняя сохранённый журнал."""
    if not isinstance(value, str) or len(value) < 16 or value[10] not in "T ":
        return None
    try:
        return datetime.fromisoformat(value).astimezone()
    except (ValueError, OverflowError, OSError):
        return None


# Совместимость с прежним именем статуса в журнале.
HistoryStatus = OutcomeStatus


@dataclass(frozen=True)
class JournalEntry:
    completed_at: str
    name: str
    action: str
    status: int
    message: str
    diagnostics: str
    attempt: int
    target: str = ""
    source_title: str = ""
    assortment_title: str = ""


@dataclass(frozen=True)
class JournalRun:
    started_at: str
    entries: tuple[JournalEntry, ...]


OPERATION_ACTIONS = ("sync", "check")


@dataclass(frozen=True)
class RunSummary:
    effective: tuple[JournalEntry, ...]
    counts: dict[int, int]
    status: HistoryStatus | None
    prepared_only: bool


def device_identity(entry: JournalEntry) -> str:
    return entry.target or entry.name


def run_summary(run: JournalRun) -> RunSummary:
    operation_entries = tuple(
        entry for entry in run.entries if entry.action in OPERATION_ACTIONS
    )
    operation_targets = {device_identity(entry) for entry in operation_entries}
    if operation_entries:
        # Keep a preparation failure for a device that never produced a sync or
        # check result. A later operation result remains the effective one.
        source = [
            entry
            for entry in run.entries
            if entry.action in OPERATION_ACTIONS
            or (
                entry.action == "prepare"
                and device_identity(entry) not in operation_targets
            )
        ]
    else:
        source = list(run.entries)
    latest: dict[str, JournalEntry] = {}
    order: list[str] = []
    for entry in source:
        identity = device_identity(entry)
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
    return RunSummary(effective, dict(counts), status, prepared_only)
