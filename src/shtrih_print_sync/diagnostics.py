"""Локальные отчёты операций без сетевых пакетов и учётных данных."""

import json
import logging
import re
import threading
from collections.abc import Callable, Generator, Iterable
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Self, cast
from uuid import uuid4

from filelock import FileLock, Timeout

from .diagnostic_settings import LogSettings, load_log_settings

MIB = 1024 * 1024
SEGMENT_BYTES = 8 * MIB
LOG_DIRECTORY = "diagnostics"
EVENT_PREFIX = "events-"
EVENT_SUFFIX = ".jsonl"
_LEGACY_REPORT = re.compile(r"operation-\d{8}T\d{12}-[0-9a-f]{12}\.txt")
LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
}

type ErrorLevel = str | int | Callable[[Exception], str | int]


def _level_value(level: str | int) -> int:
    if isinstance(level, int):
        return level
    return LEVELS.get(str(level).strip().upper(), logging.INFO)


def _level_name(value: int) -> str:
    return logging.getLevelName(value)


def _resolve_error_level(error_level: ErrorLevel, error: Exception) -> str:
    try:
        level = error_level(error) if callable(error_level) else error_level
    except Exception:
        return "ERROR"
    if isinstance(level, int):
        name = _level_name(level)
        return name if name in LEVELS else "ERROR"
    name = str(level).strip().upper()
    return name if name in LEVELS else "ERROR"


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds")


def error_summary(error: Exception) -> str:
    # Исключения HTTP и драйвера могут содержать URL и данные запроса.
    # В отчёт попадают только тип исключения и числовые коды.
    try:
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
    except Exception:
        return type(error).__name__


def _segment_seq(name: str) -> int | None:
    if not (name.startswith(EVENT_PREFIX) and name.endswith(EVENT_SUFFIX)):
        return None
    middle = name[len(EVENT_PREFIX) : -len(EVENT_SUFFIX)]
    if len(middle) <= 16 and middle.isascii() and middle.isdecimal():
        return int(middle)
    return None


def _segments(directory: Path) -> list[tuple[int, Path]]:
    try:
        paths = list(directory.glob(f"{EVENT_PREFIX}*{EVENT_SUFFIX}"))
    except OSError:
        return []
    segments = []
    for path in paths:
        seq = _segment_seq(path.name)
        if seq is not None:
            segments.append((seq, path))
    segments.sort(key=lambda item: item[0])
    return segments


def _rotation_candidates(directory: Path) -> list[tuple[Path, float, int]]:
    """Только известные файлы диагностики: сегменты событий и старые отчёты."""
    try:
        entries = list(directory.iterdir())
    except OSError:
        return []
    candidates = []
    for path in entries:
        name = path.name
        if _segment_seq(name) is None and not _LEGACY_REPORT.fullmatch(name):
            continue
        try:
            if not path.is_file():
                continue
            stat = path.stat()
        except OSError:
            continue
        candidates.append((path, stat.st_mtime, stat.st_size))
    candidates.sort(key=lambda item: (item[1], item[0].name))
    return candidates


def _operations_records(
    directory: Path, operations: set[str]
) -> dict[str, list[dict[str, object]]]:
    """Читать сегменты до начала всех запрошенных операций за один проход."""
    records: dict[str, list[dict[str, object]]] = {op: [] for op in operations}
    pending = {op.encode(): op for op in operations}
    for _, path in reversed(_segments(directory)):
        if not pending:
            break
        segment: dict[str, list[dict[str, object]]] = {}
        started: set[bytes] = set()
        try:
            with path.open("rb") as handle:
                for line in handle:
                    _, _, field = line.partition(b'"op":"')
                    encoded_op, _, _ = field.partition(b'"')
                    op = pending.get(encoded_op)
                    if op is None:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict) and record.get("op") == op:
                        segment.setdefault(op, []).append(record)
                        if record.get("type") == "start":
                            started.add(encoded_op)
        except OSError:
            pass
        for op, events in segment.items():
            records[op][:0] = events
        for encoded_op in started:
            del pending[encoded_op]
    return records


def _operation_records(directory: Path, op: str) -> list[dict[str, object]]:
    return _operations_records(directory, {op})[op]


class _LogStore:
    """Небольшие JSONL-сегменты с общим бюджетом и ротацией старых файлов."""

    def __init__(self, directory: Path, max_mib: int) -> None:
        self.directory = directory
        self.max_bytes = max(1, int(max_mib)) * MIB
        self.segment_limit = min(SEGMENT_BYTES, self.max_bytes // 4)
        self._lock = FileLock(directory / "events.lock", timeout=1.0)
        self._thread_lock = threading.Lock()

    @contextmanager
    def _guard(self) -> Generator[bool]:
        with self._thread_lock:
            try:
                self._lock.acquire()
            except (Timeout, OSError):
                yield False
                return
            try:
                yield True
            finally:
                with suppress(OSError):
                    self._lock.release()

    def prepare(self) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        with self._guard() as acquired:
            if acquired:
                self._enforce_locked()

    def append(self, record: dict[str, object]) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            payload = (
                json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
        except (OSError, TypeError, ValueError):
            return
        if len(payload) > self.max_bytes:
            return
        with self._guard() as acquired:
            if not acquired:
                return
            try:
                path = self._current_path(len(payload))
                # Бинарная запись не зависит от перевода строк Windows.
                with path.open("ab") as handle:
                    handle.write(payload)
                    handle.flush()
                self._enforce_locked(protected=path)
            except OSError:
                return

    def _current_path(self, line_size: int) -> Path:
        segments = _segments(self.directory)
        if not segments:
            return self._new_path(1)
        seq, path = segments[-1]
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        if size and size + line_size > self.segment_limit:
            return self._new_path(seq + 1)
        return path

    def _new_path(self, seq: int) -> Path:
        return self.directory / f"{EVENT_PREFIX}{seq:08d}{EVENT_SUFFIX}"

    def _enforce_locked(self, protected: Path | None = None) -> None:
        candidates = _rotation_candidates(self.directory)
        total = sum(size for _, _, size in candidates)
        if total <= self.max_bytes:
            return
        for path, _, size in candidates:
            if total <= self.max_bytes:
                break
            if protected is not None and path == protected:
                continue
            try:
                path.unlink()
            except OSError:
                continue
            total -= size


class _StoreHandler(logging.Handler):
    def __init__(self, store: _LogStore) -> None:
        super().__init__()
        self._store = store

    def emit(self, record: logging.LogRecord) -> None:
        try:
            payload = getattr(record, "diag_payload", None)
            if isinstance(payload, dict):
                self._store.append(cast(dict[str, object], payload))
        except Exception:
            # Диагностика не должна влиять на обмен с весами или 1С.
            pass


def _render_event(event: dict[str, object]) -> str:
    level = event.get("level", "INFO")
    elapsed = event.get("elapsed_ms", 0)
    message = event.get("message", "")
    plu = event.get("plu")
    product = f"ПЛУ {plu} · " if plu is not None else ""
    return f"[{level}] +{elapsed} мс · {product}{message}"


def _event_seq(record: dict[str, object]) -> int:
    value = record.get("seq")
    return value if isinstance(value, int) else 0


def _render_report(
    op: str,
    start: dict[str, object] | None,
    end: dict[str, object] | None,
    events: list[dict[str, object]],
    notes: list[str],
) -> str:
    ts = start.get("ts") if start else None
    if ts is None and events:
        ts = events[0].get("ts")
    lines = [f"Операция {op}" + (f" · {ts}" if ts else "")]
    action = start.get("action") if start else None
    lines.append(f"Действие: {action if action else '(не сохранилось)'}")
    if start and start.get("channel"):
        lines.append(f"Канал: {start['channel']}")
    level = start.get("level") if start else None
    if start is not None and level:
        budget = start.get("max_mib")
        suffix = f" · Бюджет: {budget} МиБ" if budget is not None else ""
        lines.append(f"Уровень: {level}{suffix}")
    if end:
        lines.append(f"Длительность: {end.get('duration_ms', 0)} мс")
        lines.append(
            f"События: {end.get('events', len(events))} · "
            f"Предупреждений: {end.get('warnings', 0)} · "
            f"Ошибок: {end.get('errors', 0)}"
        )
    else:
        lines.append("Длительность: (не сохранилось)")
        lines.append(f"События: {len(events)}")
    lines.extend(_render_event(event) for event in events)
    if end and end.get("ts"):
        lines.append(f"Завершение: {end['ts']}")
    if notes:
        lines.extend(f"Сохранность: {note}" for note in notes)
    elif start is not None and end is not None and end.get("ts"):
        lines.append("Сохранность: полная (начало и конец записи найдены).")
    return "\n".join(lines)


def _render_records(
    op: str,
    records: list[dict[str, object]],
    *,
    fallback: str | None = None,
) -> str:
    if not records:
        return fallback or (
            f"Отчёт операции {op} недоступен: срок хранения истёк "
            "или файлы диагностики удалены."
        )
    start = next((record for record in records if record.get("type") == "start"), None)
    end = next((record for record in records if record.get("type") == "end"), None)
    events = [record for record in records if record.get("type") == "event"]
    events.sort(key=_event_seq)
    notes: list[str] = []
    if start is None:
        notes.append("начало операции не сохранилось: часть журнала удалена ротацией.")
    if end is None:
        notes.append(
            "завершение операции не сохранилось: операция ещё выполняется "
            "или журнал удалён."
        )
    expected = end.get("events") if end else None
    if isinstance(expected, int) and len(events) < expected:
        notes.append(
            f"часть событий удалена ротацией: сохранилось {len(events)} из {expected}."
        )
    elif not isinstance(expected, int):
        seqs = [seq for record in events if (seq := _event_seq(record))]
        if seqs:
            missing = max(seqs) - len(set(seqs))
            if missing > 0:
                notes.append(f"часть событий удалена ротацией: не хватает {missing}.")
    return _render_report(op, start, end, events, notes)


class Trace:
    """Один сеанс диагностики. Передавайте только постоянные подписи и числа."""

    def __init__(
        self, action: str, directory: Path, *, transport: str | None = None
    ) -> None:
        self._directory = directory / LOG_DIRECTORY
        self._date = datetime.now(UTC)
        self._id = uuid4().hex[:12]
        self._start = monotonic()
        try:
            settings = load_log_settings(directory)
        except Exception:
            settings = LogSettings()
        self._level_value = _level_value(settings.level)
        self._level_name = _level_name(self._level_value)
        self._max_mib = max(1, int(settings.max_mib))
        self._seq = 0
        self._warnings = 0
        self._errors = 0
        self._max_level_value = logging.NOTSET
        self._end_record: dict[str, object] | None = None
        self._ended = False
        self._finished = ""
        try:
            self._store = _LogStore(self._directory, self._max_mib)
            self._store.prepare()
        except Exception:
            self._store = None
        self._logger = logging.Logger(
            f"shtrih_print_sync.diagnostics.{self._id}", level=self._level_value
        )
        self._logger.propagate = False
        self._handler = (
            _StoreHandler(self._store) if self._store else logging.NullHandler()
        )
        self._logger.addHandler(self._handler)
        self._start_record: dict[str, object] = {
            "type": "start",
            "op": self._id,
            "seq": 0,
            "ts": _iso(self._date),
            "action": action,
            "channel": transport,
            "level": self._level_name,
            "max_mib": self._max_mib,
        }
        self._append_record(self._start_record)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, error, traceback) -> None:
        try:
            if isinstance(error, Exception):
                self.note(f"Операция прервана ({error_summary(error)}).", level="ERROR")
            end: dict[str, object] = {
                "type": "end",
                "op": self._id,
                "seq": self._seq + 1,
                "ts": _iso(datetime.now(UTC)),
                "duration_ms": round((monotonic() - self._start) * 1000),
                "events": self._seq,
                "warnings": self._warnings,
                "errors": self._errors,
                "max_level": (
                    _level_name(self._max_level_value)
                    if self._max_level_value
                    else None
                ),
            }
            self._end_record = end
            self._append_record(end)
        except Exception:
            pass
        finally:
            self._ended = True
            with suppress(Exception):
                self._logger.removeHandler(self._handler)

    def _append_record(self, record: dict[str, object]) -> None:
        try:
            if self._store is not None:
                self._store.append(record)
        except Exception:
            pass

    def note(
        self, label: str, *, plu: int | None = None, level: str | int = "INFO"
    ) -> None:
        try:
            value = _level_value(level)
            if value < self._level_value:
                return
            self._seq += 1
            message = str(label)
            payload: dict[str, object] = {
                "type": "event",
                "op": self._id,
                "seq": self._seq,
                "ts": _iso(datetime.now(UTC)),
                "level": _level_name(value),
                "elapsed_ms": round((monotonic() - self._start) * 1000),
                "message": message,
                "plu": plu,
            }
            if value == logging.WARNING:
                self._warnings += 1
            if value >= logging.ERROR:
                self._errors += 1
            if value > self._max_level_value:
                self._max_level_value = value
            self._logger.log(value, message, extra={"diag_payload": payload})
        except Exception:
            # Диагностика не должна прерывать чтение или запись товаров.
            pass

    @contextmanager
    def step(
        self,
        label: str,
        *,
        plu: int | None = None,
        verbose: bool = False,
        error_level: ErrorLevel = "ERROR",
    ) -> Generator[None]:
        start = monotonic()
        try:
            yield
        except Exception as error:
            elapsed = round((monotonic() - start) * 1000)
            self.note(
                f"{label}: ошибка за {elapsed} мс ({error_summary(error)}).",
                plu=plu,
                level=_resolve_error_level(error_level, error),
            )
            raise
        else:
            elapsed = round((monotonic() - start) * 1000)
            self.note(
                f"{label}: {elapsed} мс.",
                plu=plu,
                level="DEBUG" if verbose else "INFO",
            )

    @property
    def reference(self) -> str:
        return f"trace:{self._id}"

    def _render_current(self) -> str:
        fallback = _render_report(
            self._id,
            self._start_record,
            self._end_record,
            [],
            ["файлы диагностики недоступны или уже удалены."],
        )
        try:
            records = _operation_records(self._directory, self._id)
        except Exception:
            return fallback
        return _render_records(self._id, records, fallback=fallback)

    @property
    def report(self) -> str:
        if self._finished:
            return self._finished
        text = self._render_current()
        if self._ended:
            self._finished = text
        return text


def step(
    trace: Trace | None,
    label: str,
    *,
    plu: int | None = None,
    verbose: bool = False,
    error_level: ErrorLevel = "ERROR",
) -> AbstractContextManager[None]:
    if trace is None:
        return nullcontext()
    return trace.step(label, plu=plu, verbose=verbose, error_level=error_level)


def resolve_report(directory: Path, stored: str) -> str:
    """Вернуть отчёт по ссылке ``trace:<id>``; старый текст пропустить как есть."""
    return resolve_reports(directory, [stored]).get(stored, "")


def resolve_reports(directory: Path, stored_reports: Iterable[str]) -> dict[str, str]:
    """Вернуть уникальные отчёты в порядке ссылок, читая каждый сегмент один раз."""
    unique = tuple(dict.fromkeys(stored for stored in stored_reports if stored))
    references = {
        stored: stored.removeprefix("trace:").strip()
        for stored in unique
        if stored.startswith("trace:")
    }
    operations = {op for op in references.values() if op}
    records = (
        _operations_records(directory / LOG_DIRECTORY, operations) if operations else {}
    )
    resolved = {}
    for stored in unique:
        op = references.get(stored)
        if op is None:
            resolved[stored] = stored
        elif op:
            resolved[stored] = _render_records(op, records[op])
        else:
            resolved[stored] = "Отчёт недоступен: в ссылке не указан номер операции."
    return resolved
