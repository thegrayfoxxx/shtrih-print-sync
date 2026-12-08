"""Локальные отчёты операций без сетевых пакетов и учётных данных."""

from collections import deque
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import UTC, datetime
from math import ceil
from pathlib import Path
from time import monotonic
from typing import Self
from uuid import uuid4

MAX_EVENTS = 160
MAX_REPORTS = 30
VERBOSE_SECONDS = 15 * 60
_verbose_until = 0.0


def set_verbose(enabled: bool) -> None:
    global _verbose_until
    _verbose_until = monotonic() + VERBOSE_SECONDS if enabled else 0.0


def verbose_remaining() -> int:
    return max(0, ceil(_verbose_until - monotonic()))


def error_summary(error: Exception) -> str:
    # Исключения HTTP и драйвера могут содержать URL и данные запроса.
    # В отчёт попадают только тип исключения и числовые коды.
    cause = error.__cause__ or getattr(error, "reason", None)
    descriptions = []
    for item in (error, cause):
        if not isinstance(item, Exception):
            continue
        parts = [type(item).__name__]
        for attr in ("status", "code", "internal_code"):
            value = getattr(item, attr, None)
            if type(value) is int:
                parts.append(f"{attr}={value}")
        descriptions.append(", ".join(parts))
    return " → ".join(descriptions)


class Trace:
    """Один сеанс диагностики. Передавайте только постоянные подписи и числа."""

    def __init__(
        self, action: str, directory: Path, *, transport: str | None = None
    ) -> None:
        self._directory = directory / "diagnostics"
        self._date = datetime.now(UTC)
        self._id = uuid4().hex[:12]
        self._action = action
        self._transport = transport
        self._start = monotonic()
        self._events: deque[str] = deque(maxlen=MAX_EVENTS)
        self._discarded = 0
        self._debug = bool(verbose_remaining())
        self._finished = ""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, error, traceback) -> None:
        if isinstance(error, Exception):
            self.note(f"Операция прервана ({error_summary(error)}).")
        self._finished = self.report
        try:
            self._directory.mkdir(parents=True, exist_ok=True)
            filename = f"operation-{self._date:%Y%m%dT%H%M%S%f}-{self._id}.txt"
            (self._directory / filename).write_text(self._finished, encoding="utf-8")
            reports = sorted(self._directory.glob("operation-*.txt"), reverse=True)
            for old in reports[MAX_REPORTS:]:
                old.unlink(missing_ok=True)
        except OSError:
            # Диагностика не должна прерывать чтение или запись товаров.
            pass

    def note(self, label: str, *, plu: int | None = None) -> None:
        if len(self._events) == MAX_EVENTS:
            self._discarded += 1
        elapsed = round((monotonic() - self._start) * 1000)
        product = f"ПЛУ {plu} · " if plu is not None else ""
        self._events.append(f"+{elapsed} мс · {product}{label}")

    @contextmanager
    def step(
        self, label: str, *, plu: int | None = None, verbose: bool = False
    ) -> Generator[None]:
        start = monotonic()
        try:
            yield
        except Exception as error:
            elapsed = round((monotonic() - start) * 1000)
            self.note(
                f"{label}: ошибка за {elapsed} мс ({error_summary(error)}).", plu=plu
            )
            raise
        else:
            if self._debug or not verbose:
                elapsed = round((monotonic() - start) * 1000)
                self.note(f"{label}: {elapsed} мс.", plu=plu)

    @property
    def report(self) -> str:
        if self._finished:
            return self._finished
        lines = [
            f"Операция {self._id} · {self._date.isoformat(timespec='seconds')}",
            f"Действие: {self._action}",
        ]
        if self._transport:
            lines.append(f"Канал: {self._transport}")
        lines.append(
            f"Длительность: {round((monotonic() - self._start) * 1000)} мс · "
            f"Подробный режим: {'включён' if self._debug else 'выключен'}"
        )
        if self._discarded:
            lines.append(f"Ранних событий вне отчёта: {self._discarded}.")
        return "\n".join((*lines, *self._events))


def step(
    trace: Trace | None, label: str, *, plu: int | None = None, verbose: bool = False
) -> AbstractContextManager[None]:
    return trace.step(label, plu=plu, verbose=verbose) if trace else nullcontext()
