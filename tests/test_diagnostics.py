import sqlite3
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest
from shtrih_print_sdk import (
    CatalogEntryResult,
    CatalogEntryStatus,
    ExtendedPlu,
    ResponseTimeoutError,
)

from shtrih_print_sync import diagnostics, scale
from shtrih_print_sync.catalog import Product
from shtrih_print_sync.config import Scale, ScaleTransport
from shtrih_print_sync.diagnostics import Trace, set_verbose
from shtrih_print_sync.jobs import Outcome
from shtrih_print_sync.local import History

DEVICE = Scale("Весы", "127.0.0.1", 1111, 0, "password", "test")


def test_trace_always_keeps_errors_and_never_exception_text(tmp_path, monkeypatch):
    clock = 0
    monkeypatch.setattr(diagnostics, "monotonic", lambda: clock)
    set_verbose(False)
    with Trace("Проверка", tmp_path) as trace:
        with trace.step("Успешная команда", verbose=True):
            clock += 1
        with pytest.raises(ValueError), trace.step("Ошибка", verbose=True):
            raise ValueError("secret https://publication.example")
    assert "Успешная команда" not in trace.report
    assert "Ошибка: ошибка" in trace.report
    assert "ValueError" in trace.report
    assert "secret" not in trace.report and "publication.example" not in trace.report

    try:
        set_verbose(True)
        assert diagnostics.verbose_remaining() == 900
        with Trace("Проверка", tmp_path) as trace:
            with trace.step("Успешная команда", verbose=True):
                clock += 1
        assert "Успешная команда: 1000 мс" in trace.report
        clock += 900
        assert diagnostics.verbose_remaining() == 0
    finally:
        set_verbose(False)
    assert len(list((tmp_path / "diagnostics").glob("operation-*.txt"))) == 2


def test_read_only_diagnostics_continues_after_status_timeout(tmp_path, monkeypatch):
    def status_timeout():
        raise ResponseTimeoutError("debug payload must not enter the report")

    fake = SimpleNamespace(
        read_plu_capacity=lambda: 100,
        read_status=status_timeout,
        read_extended_plu=lambda plu: SimpleNamespace(item_code=plu + 500),
        find_plu_by_item_code=lambda code: code - 500,
    )
    monkeypatch.setattr(scale, "open_scale", lambda *_: nullcontext(fake))
    with Trace("Чтение", tmp_path, transport="udp") as trace:
        result = scale.diagnose_scale(DEVICE, "1234", 25, trace=trace)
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
    monkeypatch.setattr(scale, "open_scale", lambda *_: nullcontext(fake))
    trace = Trace("Выгрузка", tmp_path, transport="udp")
    with pytest.raises(scale.ScaleError, match=expected), trace:
        scale.upload_scale(
            DEVICE, "1234", [Product(25, 501, "Товар", 12900)], trace=trace
        )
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
    history.record("check", Outcome("key", "Весы", False, "Итог", "Отчёт"), "key")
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
                read_extended_plu=lambda plu: ExtendedPlu(
                    number=plu, item_code=501, name="Товар", price_minor=8000
                ),
                find_plu_by_item_code=lookup,
                upload_catalog=upload,
            )
        finally:
            events.append("close")

    monkeypatch.setattr(scale, "open_scale", open_scale)
    device = replace(DEVICE, transport=transport)
    trace = Trace("Выгрузка", tmp_path, transport=transport.value)
    products = [Product(124, 501, "Товар", 12900)]
    if timeouts < expected_sessions:
        with trace:
            assert (
                scale.upload_scale(device, "1234", products, trace=trace).written == 1
            )
        assert events == ["open", "lookup", "close", "open", "lookup", "write", "close"]
    else:
        with pytest.raises(scale.ScaleError, match="ПЛУ 124.*Поиск по коду"), trace:
            scale.upload_scale(device, "1234", products, trace=trace)
        assert "write" not in events
    assert opened == expected_sessions
    assert ("новом UDP-сеансе" in trace.report) == (transport is ScaleTransport.UDP)
