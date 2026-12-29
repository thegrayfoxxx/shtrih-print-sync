import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from shtrih_print_sdk import (
    CatalogEntryResult,
    CatalogEntryStatus,
    DeviceError,
    ExtendedPlu,
    ResponseTimeoutError,
)

from shtrih_print_sync.application.results import Outcome, OutcomeStatus
from shtrih_print_sync.domain.catalog import Product
from shtrih_print_sync.domain.settings import Scale, ScaleTransport
from shtrih_print_sync.infrastructure.diagnostics import trace as diagnostics
from shtrih_print_sync.infrastructure.diagnostics.settings import LogSettings
from shtrih_print_sync.infrastructure.diagnostics.trace import (
    Trace,
    resolve_report,
    resolve_reports,
)
from shtrih_print_sync.infrastructure.scales import client as scale_client
from shtrih_print_sync.infrastructure.scales.client import ScaleError, diagnose_scale
from shtrih_print_sync.infrastructure.scales.upload import upload_scale
from shtrih_print_sync.infrastructure.storage.history import History

DEVICE = Scale("Весы", "127.0.0.1", 1111, 0, "password", "test")


def _settings(monkeypatch, *, level="INFO", max_mib=50):
    monkeypatch.setattr(
        diagnostics,
        "load_log_settings",
        lambda directory: LogSettings(level=level, max_mib=max_mib),
    )


@pytest.fixture(autouse=True)
def _default_diagnostic_settings(monkeypatch):
    _settings(monkeypatch)


def _records(directory):
    result = []
    for path in sorted((directory / "diagnostics").glob("events-*.jsonl")):
        if not path.stem.removeprefix("events-").isdigit():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                result.append(json.loads(line))
    return result


class ProbeScale:
    """Fake scale that fails selected operations on demand."""

    def __init__(self, records=(), *, failures=None):
        self.records = {record.number: record for record in records}
        self.failures = {
            name: list(errors) for name, errors in (failures or {}).items()
        }
        self.events = []
        self.writes = []

    def _fail(self, name):
        errors = self.failures.get(name)
        if errors:
            raise errors.pop(0)

    def read_plu_capacity(self):
        self.events.append("capacity")
        self._fail("capacity")
        return 100

    def read_status(self):
        self.events.append("status")
        self._fail("status")
        return SimpleNamespace(decimal_places=2)

    def read_extended_plu(self, plu):
        self.events.append("plu")
        self._fail("plu")
        if plu not in self.records:
            raise DeviceError("read_extended_plu", 139)
        return self.records[plu]

    def find_plu_by_item_code(self, code):
        self.events.append("lookup")
        self._fail("lookup")
        for record in self.records.values():
            if record.item_code == code:
                return record.number
        raise DeviceError("find_plu_by_item_code", 156)

    def upload_catalog(self, records):
        self.events.append("write")
        self._fail("write")
        self.writes.append(records)
        return SimpleNamespace(
            entries=tuple(
                CatalogEntryResult(record.number, CatalogEntryStatus.VERIFIED)
                for record in records
            )
        )


@contextmanager
def _open_probe(probe):
    probe.events.append("open")
    try:
        yield probe
    finally:
        probe.events.append("close")


def test_trace_always_keeps_errors_and_never_exception_text(tmp_path, monkeypatch):
    clock = 0
    monkeypatch.setattr(diagnostics, "monotonic", lambda: clock)
    _settings(monkeypatch, level="INFO")
    with Trace("Проверка", tmp_path) as trace:
        with trace.step("Успешная команда", verbose=True):
            clock += 1
        with pytest.raises(ValueError), trace.step("Ошибка", verbose=True):
            raise ValueError("secret https://publication.example")
    assert "Успешная команда" not in trace.report
    assert "Ошибка: ошибка" in trace.report
    assert "ValueError" in trace.report
    assert "secret" not in trace.report and "publication.example" not in trace.report

    _settings(monkeypatch, level="DEBUG")
    with Trace("Проверка", tmp_path) as trace:
        with trace.step("Успешная команда", verbose=True):
            clock += 1
    assert "Успешная команда: 1000 мс" in trace.report
    assert len(list((tmp_path / "diagnostics").glob("events-*.jsonl"))) >= 1


def test_level_filtering_keeps_configured_and_above(tmp_path, monkeypatch):
    _settings(monkeypatch, level="WARNING")
    with Trace("Фильтр", tmp_path) as trace:
        trace.note("Информация")
        trace.note("Отладка", level="DEBUG")
        trace.note("Предупреждение", level="WARNING")
        trace.note("Ошибка", level="ERROR")
    assert "Информация" not in trace.report
    assert "Отладка" not in trace.report
    assert "Предупреждение" in trace.report
    assert "Ошибка" in trace.report
    records = _records(tmp_path)
    events = [record for record in records if record.get("type") == "event"]
    assert [event["level"] for event in events] == ["WARNING", "ERROR"]
    end = next(record for record in records if record.get("type") == "end")
    assert end["warnings"] == 1 and end["errors"] == 1
    assert end["max_level"] == "ERROR"


def test_debug_level_records_verbose_steps(tmp_path, monkeypatch):
    _settings(monkeypatch, level="DEBUG")
    with Trace("Подробно", tmp_path) as trace:
        with trace.step("Шаг", verbose=True):
            pass
        trace.note("Обычное")
    assert "Шаг:" in trace.report
    assert "Обычное" in trace.report


def test_step_error_level_callable_marks_recoverable_warning(tmp_path, monkeypatch):
    clock = 0
    monkeypatch.setattr(diagnostics, "monotonic", lambda: clock)
    _settings(monkeypatch, level="INFO")
    with Trace("Ошибки", tmp_path) as trace:
        with (
            pytest.raises(ResponseTimeoutError),
            trace.step(
                "Таймаут",
                error_level=lambda error: (
                    "WARNING" if isinstance(error, ResponseTimeoutError) else "ERROR"
                ),
            ),
        ):
            clock += 0.25
            raise ResponseTimeoutError("raw payload")
        with pytest.raises(ValueError), trace.step("Сбой"):
            clock += 0.5
            raise ValueError("raw text")
    report = trace.report
    assert (
        "[WARNING] +250 мс · Таймаут: ошибка за 250 мс (ResponseTimeoutError)."
        in report
    )
    assert "[ERROR] +750 мс · Сбой: ошибка за 500 мс (ValueError)." in report
    assert "raw payload" not in report and "raw text" not in report


def test_step_accepts_error_level_string_and_module_helper(tmp_path, monkeypatch):
    _settings(monkeypatch, level="INFO")
    with Trace("Строка", tmp_path) as trace:
        with pytest.raises(ValueError), trace.step("Мягкая", error_level="WARNING"):
            raise ValueError("raw")
        with (
            pytest.raises(ValueError),
            diagnostics.step(trace, "Через модуль", error_level="WARNING"),
        ):
            raise ValueError("raw")
    assert trace.report.count("[WARNING]") == 2


def test_report_keeps_all_events_beyond_legacy_limit(tmp_path, monkeypatch):
    _settings(monkeypatch, level="INFO")
    with Trace("Много", tmp_path) as trace:
        for index in range(250):
            trace.note(f"Событие {index}")
    for index in range(250):
        assert f"Событие {index}" in trace.report
    events = [record for record in _records(tmp_path) if record.get("type") == "event"]
    assert len(events) == 250
    assert "Ранних событий вне отчёта" not in trace.report


def test_rotation_keeps_total_budget_and_removes_oldest(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics, "MIB", 1024)
    monkeypatch.setattr(diagnostics, "SEGMENT_BYTES", 256)
    _settings(monkeypatch, level="INFO", max_mib=1)
    labels = [f"Событие {index:03d} " + "x" * 80 for index in range(40)]
    with Trace("Ротация", tmp_path) as trace:
        for label in labels:
            trace.note(label)
    directory = tmp_path / "diagnostics"
    files = sorted(directory.glob("events-*.jsonl"))
    assert len(files) > 1
    assert sum(path.stat().st_size for path in files) <= 1024
    disk = "".join(path.read_text(encoding="utf-8") for path in files)
    assert labels[-1] in disk
    assert labels[0] not in disk
    assert labels[-1] in trace.report


def _interrupt_rotation(directory):
    unlink = Path.unlink

    def interrupt(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path.parent == directory / "diagnostics" and path.suffix == ".jsonl":
            os._exit(75)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(diagnostics, "MIB", 1024)
        patch.setattr(diagnostics, "SEGMENT_BYTES", 256)
        _settings(patch, max_mib=1)
        with Trace("Прервано", directory) as trace:
            (directory / "reference").write_text(trace.reference, encoding="utf-8")
            patch.setattr(Path, "unlink", interrupt)
            for index in range(20):
                trace.note(f"Событие {index} " + "x" * 80)


def test_restart_after_log_rotation_keeps_history_and_marks_missing_events(tmp_path):
    history = History(tmp_path / "history.sqlite3")
    history.record("check", Outcome("key", "Весы", OutcomeStatus.SUCCESS, "До"), "key")
    command = (
        "import sys; from pathlib import Path; "
        "from tests.test_diagnostics import _interrupt_rotation; "
        "_interrupt_rotation(Path(sys.argv[1]))"
    )
    result = subprocess.run([sys.executable, "-c", command, str(tmp_path)], timeout=30)
    assert result.returncode == 75
    reopened = History(tmp_path / "history.sqlite3")
    assert [row[-1] for row in reopened.recent()] == ["До"]
    reference = (tmp_path / "reference").read_text(encoding="utf-8")
    report = resolve_report(tmp_path, reference)
    assert "начало операции не сохранилось" in report
    assert "завершение операции не сохранилось" in report
    with Trace("После", tmp_path) as trace:
        trace.note("Новая запись")
    assert "Новая запись" in resolve_report(tmp_path, trace.reference)


def test_lowering_budget_applies_on_next_operation(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics, "MIB", 1024)
    monkeypatch.setattr(diagnostics, "SEGMENT_BYTES", 256)
    _settings(monkeypatch, level="INFO", max_mib=4)
    with Trace("До", tmp_path) as trace:
        for index in range(20):
            trace.note(f"Старое {index} " + "x" * 80)
    directory = tmp_path / "diagnostics"
    before = sum(path.stat().st_size for path in directory.glob("events-*.jsonl"))
    assert before > 1024
    _settings(monkeypatch, level="INFO", max_mib=1)
    with Trace("После", tmp_path) as trace:
        trace.note("Новое")
    after = sum(path.stat().st_size for path in directory.glob("events-*.jsonl"))
    assert after <= 1024
    disk = "".join(
        path.read_text(encoding="utf-8") for path in directory.glob("events-*.jsonl")
    )
    assert "Новое" in disk
    assert "Старое 0" not in disk


def test_legacy_reports_count_toward_budget_and_unrelated_files_survive(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(diagnostics, "MIB", 1024)
    monkeypatch.setattr(diagnostics, "SEGMENT_BYTES", 256)
    directory = tmp_path / "diagnostics"
    directory.mkdir()
    legacy = directory / "operation-20260101T000000000000-0123456789ab.txt"
    legacy.write_text("old " + "x" * 700, encoding="utf-8")
    old_time = 1_600_000_000
    os.utime(legacy, (old_time, old_time))
    unrelated = directory / "notes.txt"
    unrelated.write_text("keep", encoding="utf-8")
    unrelated_events = directory / "events-notes.jsonl"
    unrelated_events.write_text("keep", encoding="utf-8")
    _settings(monkeypatch, level="INFO", max_mib=1)
    with Trace("Бюджет", tmp_path) as trace:
        trace.note("Новое")
    assert not legacy.exists()
    assert unrelated.exists()
    assert unrelated_events.exists()
    active = [
        path
        for path in directory.glob("events-*.jsonl")
        if path.name != unrelated_events.name
    ]
    assert sum(path.stat().st_size for path in active) <= 1024
    assert "Новое" in trace.report


def test_reference_resolves_and_reports_partial_rotation(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics, "MIB", 1024)
    monkeypatch.setattr(diagnostics, "SEGMENT_BYTES", 200)
    _settings(monkeypatch, level="INFO", max_mib=50)
    with Trace("Ссылка", tmp_path) as trace:
        trace.note("Первое")
        trace.note("Второе")
        trace.note("Третье")
    reference = trace.reference
    assert reference.startswith("trace:")
    resolved = resolve_report(tmp_path, reference)
    assert "Первое" in resolved and "Второе" in resolved and "Третье" in resolved
    assert "Сохранность: полная" in resolved
    assert resolve_report(tmp_path, "старый отчёт") == "старый отчёт"
    assert resolve_report(tmp_path, "") == ""
    assert "недоступен" in resolve_report(tmp_path, "trace:deadbeefcafe")

    directory = tmp_path / "diagnostics"
    start_file = next(
        path
        for path in directory.glob("events-*.jsonl")
        if '"type":"start"' in path.read_text(encoding="utf-8")
    )
    start_file.unlink()
    partial = resolve_report(tmp_path, reference)
    assert "Второе" in partial and "Третье" in partial
    assert "начало операции не сохранилось" in partial


def test_grouped_diagnostics_keep_interleaved_operations_separate(tmp_path):
    with Trace("Первая операция", tmp_path) as first:
        first.note("Первое событие")
        with Trace("Вторая операция", tmp_path) as second:
            second.note("Второе событие")
        first.note("Последнее событие")

    missing = "trace:missing"
    legacy = "Старый отчёт"
    reports = resolve_reports(
        tmp_path, [first.reference, second.reference, first.reference, missing, legacy]
    )
    assert list(reports) == [first.reference, second.reference, missing, legacy]
    assert "Первое событие" in reports[first.reference]
    assert "Последнее событие" in reports[first.reference]
    assert "Второе событие" not in reports[first.reference]
    assert "Второе событие" in reports[second.reference]
    assert "недоступен" in reports[missing]
    assert reports[legacy] == legacy


def test_correlation_metadata_has_start_end_and_counts(tmp_path, monkeypatch):
    _settings(monkeypatch, level="INFO")
    with Trace("Корреляция", tmp_path, transport="udp") as trace:
        trace.note("Предупреждение", level="WARNING")
        trace.note("Ошибка", level="ERROR")
    records = _records(tmp_path)
    start = next(record for record in records if record.get("type") == "start")
    end = next(record for record in records if record.get("type") == "end")
    op = trace.reference.removeprefix("trace:")
    assert start["op"] == op and end["op"] == op
    assert start["channel"] == "udp"
    assert start["level"] == "INFO"
    assert end["events"] == 2
    assert end["warnings"] == 1
    assert end["errors"] == 1
    assert end["max_level"] == "ERROR"
    assert end["seq"] == 3


def test_trace_creation_failure_does_not_interrupt_operation(tmp_path, monkeypatch):
    def fail(*args):
        raise OSError("PRIVATE")

    monkeypatch.setattr(diagnostics, "_LogStore", fail)
    with Trace("Проверка", tmp_path) as trace, trace.step("Подключение"):
        trace.note("Выполнено")
    assert "PRIVATE" not in trace.report and "недоступны" in trace.report


def test_storage_errors_do_not_escape_exchange(tmp_path, monkeypatch):
    _settings(monkeypatch, level="INFO")

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(diagnostics._LogStore, "append", broken)
    with Trace("Сбой диска", tmp_path) as trace:
        trace.note("Событие")
    assert "Сбой диска" in trace.report
    assert "недоступны" in trace.report
    assert "События: 1" in trace.report


def test_read_only_diagnostics_continues_after_status_timeout(tmp_path, monkeypatch):
    def status_timeout():
        raise ResponseTimeoutError("debug payload must not enter the report")

    fake = SimpleNamespace(
        read_plu_capacity=lambda: 100,
        read_status=status_timeout,
        read_extended_plu=lambda plu: SimpleNamespace(item_code=plu + 500),
        find_plu_by_item_code=lambda code: code - 500,
    )
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: nullcontext(fake))
    with Trace("Чтение", tmp_path, transport="udp") as trace:
        result = diagnose_scale(DEVICE, "1234", 25, trace=trace)
    assert "Чтение статуса весов: Истекло время ожидания ответа." in result
    assert "Поиск по коду вернул ПЛУ 25." in result
    assert "ResponseTimeoutError" in trace.report
    assert "debug payload" not in trace.report


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (CatalogEntryStatus.UNKNOWN, "результат записи неизвестен"),
        (
            CatalogEntryStatus.ACKNOWLEDGED,
            "запись подтверждена, но данные не удалось проверить",
        ),
    ],
)
def test_upload_distinguishes_write_and_read_back_timeout(
    tmp_path, monkeypatch, outcome, expected
):
    def write(records):
        assert len(records) == 1
        return SimpleNamespace(
            entries=(CatalogEntryResult(25, outcome, ResponseTimeoutError()),)
        )

    fake = SimpleNamespace(
        read_plu_capacity=lambda: 100,
        read_status=lambda: SimpleNamespace(decimal_places=2),
        read_extended_plu=lambda plu: ExtendedPlu(
            number=plu, item_code=501, name="Старое название", price_minor=8000
        ),
        find_plu_by_item_code=lambda _code: 25,
        upload_catalog=write,
    )
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: nullcontext(fake))
    trace = Trace("Выгрузка", tmp_path, transport="udp")
    with pytest.raises(ScaleError, match=expected), trace:
        upload_scale(DEVICE, "1234", [Product(25, 501, "Товар", 12900)], trace=trace)
    assert f"Результат записи: {outcome.name}" in trace.report


def test_history_keeps_legacy_rows_and_stores_reports_separately(tmp_path):
    path = tmp_path / "history.sqlite3"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("""
            CREATE TABLE results (
                id INTEGER PRIMARY KEY,
                completed_at TEXT, target TEXT, name TEXT, action TEXT, ok INTEGER, message TEXT
            )
        """)
        connection.execute(
            "INSERT INTO results VALUES (1, '2026-12-08T00:00:00+00:00', 'key', 'Весы', 'sync', 1, 'Готово')"
        )
    history = History(path)
    assert history.recent_detailed()[0][-1] == ""
    history.record(
        "check", Outcome("key", "Весы", OutcomeStatus.ERROR, "Итог", "Отчёт"), "key"
    )
    assert history.recent()[0][-1] == "Итог"
    assert history.recent_detailed()[0][-1] == "Отчёт"
    assert "key" in history.last_successes()


@pytest.mark.parametrize(
    ("transport", "timeouts", "expected_sessions"),
    [
        (ScaleTransport.UDP, 1, 2),
        (ScaleTransport.UDP, 2, 2),
        (ScaleTransport.DRIVER, 1, 1),
    ],
)
def test_preflight_timeout_reopens_udp_once_before_any_write(
    tmp_path, monkeypatch, transport, timeouts, expected_sessions
):
    events = []
    opened = 0

    def lookup(_code):
        events.append("lookup")
        if opened <= timeouts:
            raise ResponseTimeoutError()
        return 124

    def read_plu(plu):
        events.append("read")
        return ExtendedPlu(number=plu, item_code=501, name="Товар", price_minor=8000)

    def upload(_records):
        events.append("write")
        return SimpleNamespace(
            entries=(CatalogEntryResult(124, CatalogEntryStatus.VERIFIED),)
        )

    @contextmanager
    def open_scale(*_args):
        nonlocal opened
        opened += 1
        events.append("open")
        try:
            yield SimpleNamespace(
                read_plu_capacity=lambda: 200,
                read_status=lambda: SimpleNamespace(decimal_places=2),
                read_extended_plu=read_plu,
                find_plu_by_item_code=lookup,
                upload_catalog=upload,
            )
        finally:
            events.append("close")

    monkeypatch.setattr(scale_client, "open_scale", open_scale)
    device = replace(DEVICE, transport=transport)
    trace = Trace("Выгрузка", tmp_path, transport=transport.value)
    products = [Product(124, 501, "Товар", 12900)]
    if timeouts < expected_sessions:
        with trace:
            assert upload_scale(device, "1234", products, trace=trace).written == 1
        assert events == [
            "open",
            "read",
            "lookup",
            "close",
            "open",
            "lookup",
            "write",
            "close",
        ]
    else:
        with pytest.raises(ScaleError, match="ПЛУ 124.*Поиск по коду"), trace:
            upload_scale(device, "1234", products, trace=trace)
        assert "write" not in events
    assert opened == expected_sessions
    retry_note = "Таймаут чтения. Повтор запроса в новом UDP-сеансе (1 из 1)."
    assert (retry_note in trace.report) is (transport is ScaleTransport.UDP)


@pytest.mark.parametrize(
    ("stage", "expected_events"),
    [
        (
            "capacity",
            [
                "open",
                "capacity",
                "close",
                "open",
                "capacity",
                "status",
                "plu",
                "lookup",
                "write",
                "close",
            ],
        ),
        (
            "status",
            [
                "open",
                "capacity",
                "status",
                "close",
                "open",
                "status",
                "plu",
                "lookup",
                "write",
                "close",
            ],
        ),
        (
            "plu",
            [
                "open",
                "capacity",
                "status",
                "plu",
                "close",
                "open",
                "plu",
                "lookup",
                "write",
                "close",
            ],
        ),
        (
            "lookup",
            [
                "open",
                "capacity",
                "status",
                "plu",
                "lookup",
                "close",
                "open",
                "lookup",
                "write",
                "close",
            ],
        ),
    ],
)
def test_udp_preflight_retries_only_timed_out_request(
    tmp_path, monkeypatch, stage, expected_events
):
    probe = ProbeScale(
        [ExtendedPlu(number=1, item_code=501, name="Старое", price_minor=8000)],
        failures={stage: [ResponseTimeoutError()]},
    )
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: _open_probe(probe))
    trace = Trace("Выгрузка", tmp_path, transport="udp")

    with trace:
        result = upload_scale(
            replace(DEVICE, udp_read_retries=1),
            "1234",
            [Product(1, 501, "Новое", 12900)],
            trace=trace,
        )

    assert result.written == 1
    assert probe.events == expected_events
    assert trace.report.count("Повтор запроса в новом UDP-сеансе") == 1
    assert "Таймаут чтения. Повтор запроса в новом UDP-сеансе (1 из 1)." in trace.report


def test_udp_preflight_retry_budget_resets_for_each_request(tmp_path, monkeypatch):
    probe = ProbeScale(
        [ExtendedPlu(number=1, item_code=501, name="Старое", price_minor=8000)],
        failures={
            "capacity": [ResponseTimeoutError()],
            "status": [ResponseTimeoutError()],
        },
    )
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: _open_probe(probe))
    trace = Trace("Выгрузка", tmp_path, transport="udp")

    with trace:
        result = upload_scale(
            replace(DEVICE, udp_read_retries=1),
            "1234",
            [Product(1, 501, "Новое", 12900)],
            trace=trace,
        )

    assert result.written == 1
    assert probe.events == [
        "open",
        "capacity",
        "close",
        "open",
        "capacity",
        "status",
        "close",
        "open",
        "status",
        "plu",
        "lookup",
        "write",
        "close",
    ]
    assert trace.report.count("(1 из 1)") == 2


def test_udp_preflight_uses_configured_retry_count(tmp_path, monkeypatch):
    probe = ProbeScale(
        [ExtendedPlu(number=1, item_code=501, name="Старое", price_minor=8000)],
        failures={"lookup": [ResponseTimeoutError(), ResponseTimeoutError()]},
    )
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: _open_probe(probe))
    trace = Trace("Выгрузка", tmp_path, transport="udp")

    with trace:
        result = upload_scale(
            replace(DEVICE, udp_read_retries=2),
            "1234",
            [Product(1, 501, "Новое", 12900)],
            trace=trace,
        )

    assert result.written == 1
    assert probe.events == [
        "open",
        "capacity",
        "status",
        "plu",
        "lookup",
        "close",
        "open",
        "lookup",
        "close",
        "open",
        "lookup",
        "write",
        "close",
    ]
    assert "(1 из 2)" in trace.report and "(2 из 2)" in trace.report


def test_status_loss_before_upload_leaves_catalog_untouched(monkeypatch):
    probe = ProbeScale(
        failures={"status": [ResponseTimeoutError(), ResponseTimeoutError()]}
    )
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: _open_probe(probe))
    with pytest.raises(ScaleError, match="статуса"):
        upload_scale(
            replace(DEVICE, udp_read_retries=1),
            "1234",
            [Product(1, 501, "Новое", 12900)],
        )
    assert probe.events.count("status") == 2
    assert "plu" not in probe.events and "write" not in probe.events


def test_udp_preflight_stops_after_retry_budget_is_exhausted(tmp_path, monkeypatch):
    probe = ProbeScale(
        [ExtendedPlu(number=1, item_code=501, name="Старое", price_minor=8000)],
        failures={
            "lookup": [
                ResponseTimeoutError(),
                ResponseTimeoutError(),
                ResponseTimeoutError(),
            ]
        },
    )
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: _open_probe(probe))
    trace = Trace("Выгрузка", tmp_path, transport="udp")

    with pytest.raises(ScaleError, match="ПЛУ 1.*Поиск по коду"), trace:
        upload_scale(
            replace(DEVICE, udp_read_retries=2),
            "1234",
            [Product(1, 501, "Новое", 12900)],
            trace=trace,
        )

    assert probe.events == [
        "open",
        "capacity",
        "status",
        "plu",
        "lookup",
        "close",
        "open",
        "lookup",
        "close",
        "open",
        "lookup",
        "close",
    ]
    assert "write" not in probe.events
    assert "(2 из 2)" in trace.report and "(3 из 2)" not in trace.report


@pytest.mark.parametrize(
    ("transport", "retries"),
    [(ScaleTransport.DRIVER, 5), (ScaleTransport.UDP, 0)],
)
def test_preflight_does_not_retry_without_udp_budget(
    tmp_path, monkeypatch, transport, retries
):
    probe = ProbeScale(
        [ExtendedPlu(number=1, item_code=501, name="Старое", price_minor=8000)],
        failures={"lookup": [ResponseTimeoutError()]},
    )
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: _open_probe(probe))
    trace = Trace("Выгрузка", tmp_path, transport=transport.value)

    with pytest.raises(ScaleError, match="Поиск по коду"), trace:
        upload_scale(
            replace(DEVICE, transport=transport, udp_read_retries=retries),
            "1234",
            [Product(1, 501, "Новое", 12900)],
            trace=trace,
        )

    assert probe.events == [
        "open",
        "capacity",
        "status",
        "plu",
        "lookup",
        "close",
    ]
    assert "write" not in probe.events
    assert "Повтор запроса в новом UDP-сеансе" not in trace.report


def test_preflight_does_not_retry_non_timeout_error(tmp_path, monkeypatch):
    probe = ProbeScale(
        [ExtendedPlu(number=1, item_code=501, name="Старое", price_minor=8000)],
        failures={"lookup": [DeviceError("find_plu_by_item_code", 7)]},
    )
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: _open_probe(probe))
    trace = Trace("Выгрузка", tmp_path, transport="udp")

    with pytest.raises(ScaleError, match="Поиск по коду"), trace:
        upload_scale(
            replace(DEVICE, udp_read_retries=5),
            "1234",
            [Product(1, 501, "Новое", 12900)],
            trace=trace,
        )

    assert probe.events == [
        "open",
        "capacity",
        "status",
        "plu",
        "lookup",
        "close",
    ]
    assert "write" not in probe.events
    assert "Повтор запроса в новом UDP-сеансе" not in trace.report


def test_write_timeout_is_not_retried(tmp_path, monkeypatch):
    probe = ProbeScale(
        [ExtendedPlu(number=1, item_code=501, name="Старое", price_minor=8000)],
        failures={"write": [ResponseTimeoutError()]},
    )
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: _open_probe(probe))
    trace = Trace("Выгрузка", tmp_path, transport="udp")

    with pytest.raises(ScaleError, match="Запись и контрольное чтение"), trace:
        upload_scale(
            replace(DEVICE, udp_read_retries=5),
            "1234",
            [Product(1, 501, "Новое", 12900)],
            trace=trace,
        )

    assert probe.events == [
        "open",
        "capacity",
        "status",
        "plu",
        "lookup",
        "write",
        "close",
    ]
    assert "Повтор запроса в новом UDP-сеансе" not in trace.report
