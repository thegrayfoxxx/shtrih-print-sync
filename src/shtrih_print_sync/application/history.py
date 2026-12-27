"""Записи и запуски журнала операций."""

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
