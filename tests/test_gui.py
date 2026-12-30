import json
import os
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import closing, nullcontext
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QLabel,
    QLineEdit,
    QPushButton,
)

from shtrih_print_sync import cli
from shtrih_print_sync.application.results import (
    Action,
    Outcome,
    OutcomeStatus,
    PreparationError,
    PreparationResult,
    ScalePlanOutcome,
    ScaleProgress,
    UploadResult,
    WritePlanEntry,
)
from shtrih_print_sync.domain.catalog import CatalogIssue, CatalogResult, Product
from shtrih_print_sync.domain.schema import Fields, NamedReference, PublishedSchema
from shtrih_print_sync.domain.settings import MissingPrice, ScaleTransport, Settings
from shtrih_print_sync.domain.validation import section
from shtrih_print_sync.domain.values import EMPTY_GUID
from shtrih_print_sync.gui import initialize_style
from shtrih_print_sync.infrastructure import jobs
from shtrih_print_sync.infrastructure.diagnostics.settings import (
    LogSettings,
    load_log_settings,
)
from shtrih_print_sync.infrastructure.diagnostics.trace import Trace, resolve_report
from shtrih_print_sync.infrastructure.jobs import SecretReader
from shtrih_print_sync.infrastructure.odata.prices import UNIT_CATALOG
from shtrih_print_sync.infrastructure.storage.config import parse_settings
from shtrih_print_sync.infrastructure.storage.files import write_json
from shtrih_print_sync.infrastructure.storage.history import History
from shtrih_print_sync.infrastructure.storage.local import LocalSettings
from shtrih_print_sync.infrastructure.storage.settings import credential_refs
from shtrih_print_sync.infrastructure.storage.transfer import (
    export_settings,
    read_settings_export,
)
from shtrih_print_sync.infrastructure.updates.package import UpdateProgress
from shtrih_print_sync.infrastructure.updates.releases import (
    LATEST_RELEASE_URL,
    CachedReleaseCheck,
    ReleaseCheck,
    UpdateCheckError,
    load_cached_check,
    save_cached_check,
)
from shtrih_print_sync.presentation.formatting import format_write_plan, upload_summary
from shtrih_print_sync.presentation.journal import local_time
from shtrih_print_sync.ui.editors.catalog_preview import CatalogPreview
from shtrih_print_sync.ui.editors.price_policy_fields import PricePolicyFields
from shtrih_print_sync.ui.editors.product_groups import ProductGroupFields
from shtrih_print_sync.ui.editors.profile_wizard import ProfileWizard
from shtrih_print_sync.ui.exchange import ExchangePage, journal_target
from shtrih_print_sync.ui.journal import JournalPage
from shtrih_print_sync.ui.settings.settings_map import (
    ScaleMapCheckStatus,
)
from shtrih_print_sync.ui.widgets.operator import ActionRow
from shtrih_print_sync.ui.window import OperatorWindow


@pytest.fixture(scope="module")
def qt() -> Iterator[QApplication]:
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("QT_QPA_PLATFORM", os.getenv("QT_QPA_PLATFORM", "offscreen"))
        existing = QApplication.instance()
        app = existing if isinstance(existing, QApplication) else QApplication([])
        initialize_style(app)
        yield app


def wait_for(predicate: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 30
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(20)
    assert predicate()


def test_retry_selects_only_failed_scales(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: SimpleNamespace(get_password=lambda *_: "test-secret"),
    )
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    settings_data = {
        "source": {
            "url": "https://example.com/a/sbm/demo",
            "username_env": "user",
            "password_env": "password",
        },
        "profiles": {
            "retail": {
                "entity": "Catalog_Goods",
                "filter": "IsWeighted eq true",
                "plu": "PLU",
                "code": "Code",
                "name": "Description",
                "price": "Price",
            },
        },
        "scales": {
            key: {
                "name": key,
                "host": "127.0.0.1",
                "port": port,
                "profile": "retail",
                "password_env": key,
            }
            for key, port in [("front", 1111), ("back", 1112)]
        },
    }
    scales = settings_data["scales"]
    scales["back"]["transport"] = "driver"
    parsed = parse_settings(settings_data)
    assert parsed.scales["front"].transport is ScaleTransport.UDP
    assert parsed.scales["front"].local_port == 0
    assert parsed.scales["back"].transport is ScaleTransport.DRIVER
    write_json(storage.path, settings_data)
    runs: list[list[str]] = []
    preparations: list[list[str]] = []
    write_gate = Event()
    prepared = {
        "retail": CatalogResult([Product(4, 1234, "Яблоки", 12990)], ["Без цены"])
    }

    async def prepare(settings, keys, get_secret, *, trace):
        preparations.append(keys.copy())
        return prepared

    def exchange(
        settings: Settings,
        keys: list[str],
        action: Action,
        get_secret: SecretReader,
        on_progress: Callable[[str], None],
        on_result: Callable[[Outcome], None],
        *,
        prepared: dict[str, PreparationResult] | None = None,
        diagnostics_directory: Path | None = None,
        on_scale_progress: Callable[[ScaleProgress], None] | None = None,
        stop_requested: Callable[[], bool] | None = None,
        before_upload: Callable[[str], None] | None = None,
    ) -> None:
        if action == "check":
            for key in keys:
                on_result(
                    Outcome(
                        key,
                        settings.scales[key].name,
                        OutcomeStatus.SUCCESS,
                        "На связи.",
                    )
                )
            return
        assert prepared is not None
        assert prepared["retail"] is catalog
        runs.append(keys.copy())
        on_progress("Выгрузка")
        assert on_scale_progress is not None
        assert before_upload is not None
        for index, key in enumerate(keys, start=1):
            before_upload(key)
            on_scale_progress(ScaleProgress(key, "Сверка записей…", index, len(keys)))
            if len(runs) == 1 and index == 1:
                assert write_gate.wait(timeout=10)
            ok = key == "front" or len(runs) > 1
            on_result(
                Outcome(
                    key,
                    settings.scales[key].name,
                    OutcomeStatus.SUCCESS if ok else OutcomeStatus.ERROR,
                    "Тест",
                    "Отчёт без секретов",
                )
            )

    catalog = prepared["retail"]
    monkeypatch.setattr("shtrih_print_sync.ui.exchange.prepare_upload", prepare)
    monkeypatch.setattr("shtrih_print_sync.ui.exchange.run_scales", exchange)
    monkeypatch.setattr(
        "shtrih_print_sync.ui.settings.scales.operation_lock",
        lambda _name: nullcontext(),
    )

    def diagnose(scale, password, plu, *, trace):
        assert plu == 42 and scale.transport == ScaleTransport.DRIVER
        trace.note("Чтение проверено.")
        return "ПЛУ 42 прочитан."

    monkeypatch.setattr("shtrih_print_sync.ui.settings.scales.diagnose_scale", diagnose)
    history = History(tmp_path / "test.sqlite3")
    window = OperatorWindow(storage, history)
    app = window.exchange
    window.resize(660, 360)
    window.show()

    try:
        for row in range(app.scales.rowCount()):
            target = app.scales.item(row, 0)
            assert target is not None
            target.setCheckState(Qt.CheckState.Checked)
        assert app.upload_button.isEnabled()
        app.upload_button.click()
        wait_for(lambda: app.job is None)
        assert runs == []
        assert app.upload_button.text() == "Подтвердить частичную выгрузку"
        assert app.summary_label.isVisible()
        assert app.summary_button.isVisible()
        summary = app.write_summary
        assert "К записи: 2 из 2" in summary
        assert "front, back" in summary
        assert summary.count("Товаров на каждых весах: 1, пропущено: 1.") == 1
        back = app.scales.item(app.rows["back"], 0)
        assert back is not None
        back.setCheckState(Qt.CheckState.Unchecked)
        assert app.upload_button.text() == "Выгрузить на выбранные весы"
        assert not app.write_summary
        app.upload_button.click()
        wait_for(lambda: app.job is None)
        assert preparations[-1] == ["front"]
        assert_visible_button(app.upload_button)
        assert_visible_button(app.cancel_upload_button)
        QTest.keyClick(app.cancel_upload_button, Qt.Key.Key_Space)
        assert not app.write_summary
        assert runs == []
        back.setCheckState(Qt.CheckState.Checked)
        catalog.skipped.clear()
        app.upload_button.click()
        wait_for(lambda: "front (1 из 2): Сверка записей…" in app.status.text())
        assert set(preparations[-1]) == {"front", "back"}
        assert not app.upload_button.isEnabled()
        assert not app.write_summary
        front_result = app.scales.item(app.rows["front"], 3)
        back_result = app.scales.item(app.rows["back"], 3)
        assert front_result is not None and front_result.text() == "Сверка записей…"
        assert back_result is not None and back_result.text() == "Ожидание выгрузки"
        assert app.progress.maximum() == 2 and app.progress.value() == 0
        assert len(history.pending_syncs()) == 1
        write_gate.set()
        wait_for(lambda: app.job is None)
        assert len(runs) == 1 and set(runs[0]) == {"front", "back"}
        assert app.retry_button.isEnabled()
        assert app.retry_button.text() == "Повторить выгрузку (1)"
        retry_summary = app.write_summary
        assert "К повторной записи: весы с ошибками (1)" in retry_summary
        assert "back" in retry_summary and "front" not in retry_summary
        failed = app.scales.item(app.rows["back"], 3)
        assert failed is not None and failed.text() == "Ошибка · Тест"
        assert_visible_button(app.retry_button)
        app.scales.setCurrentCell(app.rows["back"], 3)
        QTest.keyClick(app.summary_button, Qt.Key.Key_Space)
        assert app.reports.text.isVisible() and app.reports.text.window() is window
        assert "Тест" in app.reports.text.toPlainText()
        QTest.keyClick(app.reports.text, Qt.Key.Key_Escape)
        assert not app.reports.report.isVisible()
        assert app.scales.currentRow() == app.rows["back"]
        app.check_button.click()
        wait_for(lambda: app.job is None)
        assert app.retry_button.isEnabled()
        back.setCheckState(Qt.CheckState.Unchecked)
        assert not app.retry_button.isEnabled()
        assert not app.write_summary
        assert "повтор" in window.updates._install_wait_reason()
        back.setCheckState(Qt.CheckState.Checked)
        QTest.keyClick(app.retry_button, Qt.Key.Key_Space)
        QTest.keyClick(app.retry_button, Qt.Key.Key_Space)
        wait_for(lambda: app.job is None)
        assert not window.updates._install_wait_reason()
        assert len(runs) == 2 and runs[1] == ["back"]
        assert len(preparations) == 3
        assert not app.retry_button.isEnabled()
        assert len(history.last_successes()) == 2
        assert not history.pending_syncs()
        assert len([row for row in history.recent() if row[2] == "sync"]) == 3

        window.nav_buttons[1].click()
        assert window.pages.currentWidget() is window.journal
        assert window.journal.entries.rowCount() == 4
        latest, check_run, *_ = history.recent_runs()
        assert {entry.action for entry in check_run.entries} == {"check"}
        assert [
            (entry.action, entry.name, entry.attempt) for entry in latest.entries
        ] == [
            ("prepare", "front", 0),
            ("prepare", "back", 0),
            ("sync", "front", 0),
            ("sync", "back", 0),
            ("sync", "back", 1),
        ]
        window.journal.copy_report.click()
        wait_for(window.journal.copy_report.isEnabled)
        report = qt.clipboard().text()
        assert "Повтор" in report and "front" in report and "back" in report
        assert report.count("Отчёт без секретов") == 1
        window.nav_buttons[2].click()
        assert window.pages.currentWidget() is window.settings
        page = window.settings
        assert page.window() is window
        visible_windows = [
            widget for widget in qt.topLevelWidgets() if widget.isVisible()
        ]
        assert visible_windows == [window]

        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        assert [page._tabs.tabText(index) for index in range(page._tabs.count())] == [
            "1С",
            "Ассортимент",
            "Весы",
            "Обслуживание",
        ]
        page._tabs.setCurrentIndex(page._scales_tab)
        page.scales._open_scale_form(None)
        assert not page.scales._scale_advanced_button.isChecked()
        assert not page.scales._scale_batch.isVisible()
        assert page.scales._scale_transport.currentData() == "udp"
        assert not page.scales._scale_batch.isChecked()
        assert not page.scales._scale_fast_load.isChecked()
        assert not page.scales._scale_lookup_new_only.isChecked()
        assert page.scales._scale_udp_read_retries.isEnabled()
        assert page.scales._scale_udp_read_retries.currentData() == 1
        page.scales._cancel_scale()
        page.scales._open_scale_form("front")
        page.scales._scale_advanced_button.click()
        assert page.scales._scale_batch.isVisible()
        page.scales._scale_udp_read_retries.setCurrentIndex(
            page.scales._scale_udp_read_retries.findData(3)
        )
        page.scales._scale_transport.setCurrentIndex(
            page.scales._scale_transport.findData("driver")
        )
        assert not page.scales._scale_udp_read_retries.isEnabled()
        page.scales._scale_edits["timeout"].setText("2.5")
        page.scales._scale_batch.setChecked(True)
        page.scales._scale_fast_load.setChecked(True)
        assert page.scales._scale_fast_load_warning.isVisible()
        assert "взвешивание и печать" in page.scales._scale_fast_load_warning.text()
        page.scales._scale_lookup_new_only.setChecked(True)
        assert not page.scales._scale_verify_messages.isEnabled()
        assert page.scales._scale_verify_messages.isChecked()
        page.scales._scale_upload_descriptions.setChecked(True)
        assert page.scales._scale_verify_messages.isEnabled()
        page.scales._scale_verify_messages.setChecked(False)
        page.scales._scale_upload_descriptions.setChecked(False)
        assert not page.scales._scale_verify_messages.isEnabled()
        page.scales._save_scale()
        saved = parse_settings(storage.read()).scales["front"]
        assert saved.transport is ScaleTransport.DRIVER
        assert saved.timeout == 2.5
        assert saved.batch_upload is True
        assert saved.fast_load is True
        assert saved.lookup_new_plu_only is True
        assert saved.udp_read_retries == 3
        assert saved.upload_descriptions is False
        assert saved.verify_messages is False
        page.scales._open_scale_form("front")
        assert not page.scales._scale_advanced_button.isChecked()
        assert not page.scales._scale_batch.isVisible()
        assert page.scales._scale_batch.isChecked()
        assert page.scales._scale_fast_load.isChecked()
        assert page.scales._scale_lookup_new_only.isChecked()
        assert page.scales._scale_udp_read_retries.currentData() == 3
        assert not page.scales._scale_udp_read_retries.isEnabled()
        page.scales._scale_upload_descriptions.setChecked(True)
        assert page.scales._scale_verify_messages.isEnabled()
        assert not page.scales._scale_verify_messages.isChecked()
        page.scales._scale_upload_descriptions.setChecked(False)
        page.scales._scale_fast_load.setChecked(False)
        assert page.dirty
        page.scales._save_scale()
        assert not parse_settings(storage.read()).scales["front"].fast_load
        page.scales._scale_diagnose.click()
        assert page.scales._scale_diagnostics.isVisible()
        page.scales._diagnostic_plu.setText("42")
        page.scales._run_scale_diagnostics()
        wait_for(lambda: not window.settings_busy)
        assert "ПЛУ 42 прочитан" in page.scales._diagnostic_output.toPlainText()
        page.scales._diagnostic_copy.click()
        assert "Канал: driver" in qt.clipboard().text()
        assert "test-secret" not in qt.clipboard().text()

        def plan_scales(settings, keys, get_secret, *, diagnostics_directory):
            assert keys == ["back"]
            return [
                ScalePlanOutcome(
                    "back",
                    settings.scales["back"].name,
                    (
                        WritePlanEntry(
                            Product(42, 1234, "Яблоки", 12990), "changed", 11990
                        ),
                    ),
                )
            ]

        with monkeypatch.context() as planning:
            planning.setattr(
                "shtrih_print_sync.ui.settings.scales.plan_scales", plan_scales
            )
            page._select_key(page.scales._scale_list, "back")
            assert page.scales._scale_plan.isEnabled()
            page.scales._scale_plan.click()
            wait_for(lambda: page.scales.reports.text.isVisible())
            assert page.scales.reports.text.window() is window
            text = page.scales.reports.text.toPlainText()
            assert "back — план записи без изменения весов" in text
            assert "119,90 → 129,90 ₽/кг" in text
            page.scales.reports.back.click()
            assert page.scales._scale_plan.isVisible()
            assert page._selected_key(page.scales._scale_list) == "back"
        page._tabs.setCurrentIndex(page._source_tab)
        page.sources._source_button.click()
        page.sources._source_url.setText("https://example.com/a/sbm/new")
        assert page.dirty

        window.nav_buttons[0].click()
        assert window.pages.currentWidget() is app
        window.nav_buttons[2].click()
        assert page._auth_panel.isVisible()
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        assert page.sources._source_url.text() == "https://example.com/a/sbm/new"
        assert not window.close()
        assert window.close_notice.isVisible()
        assert [widget for widget in qt.topLevelWidgets() if widget.isVisible()] == [
            window
        ]
        window.close_discard.click()
        assert not window.isVisible()
    finally:
        write_gate.set()
        app.executor.shutdown(wait=True)
        if window.isVisible():
            app.collect_results()
            window.discard_and_close()


def test_write_summary_separates_assortments_and_excludes_failed_scales(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    storage = LocalSettings(tmp_path)
    profile = {
        "entity": "Catalog_Goods",
        "filter": "IsWeighted eq true",
        "plu": "PLU",
        "code": "Code",
        "name": "Description",
        "price": "Price",
    }
    profiles = {"retail": "Прилавок", "bakery": "Пекарня", "other": "Другой"}
    write_json(
        storage.path,
        {
            "source": {
                "url": "https://example.com/base",
                "username_env": "user",
                "password_env": "password",
            },
            "profiles": {
                key: {**profile, "title": title} for key, title in profiles.items()
            },
            "scales": {
                key: {
                    "name": f"Весы {port}",
                    "host": "127.0.0.1",
                    "port": port,
                    "profile": key,
                    "password_env": key,
                }
                for port, key in enumerate(profiles, start=1111)
            },
        },
    )
    page = ExchangePage(storage, History(tmp_path / "test.sqlite3"))
    page.select_all()
    page.session.begin(page.selected_keys())
    apples = Product(4, 1234, "Яблоки", 12990)
    bread = Product(5, 1235, "Хлеб", 15990)
    assert not page.finish_prepare(
        {
            "retail": CatalogResult([apples], ["Без цены"]),
            "bakery": CatalogResult([apples, bread], []),
            "other": PreparationError(
                "catalog", "default", "other", "Ассортимент не прочитан"
            ),
        },
        "",
    )
    page.update_buttons()

    assert page.upload_keys() == ["retail", "bakery"]
    assert page.write_summary.splitlines() == [
        "К записи: 2 из 3 отмеченных весов.",
        "«Прилавок» — Весы 1111. Товаров на каждых весах: 1, пропущено: 1.",
        "  • Без цены",
        "«Пекарня» — Весы 1112. Товаров на каждых весах: 2, пропущено: 0.",
        "Не получат данные: Весы 1113. Подготовка не удалась.",
        "Ранее записанные данные пропущенных товаров останутся на весах.",
    ]

    def exchange(settings, keys, action, get_secret, on_progress, on_result, **kwargs):
        assert keys == ["retail", "bakery"]
        for key in keys:
            on_result(
                Outcome(
                    key,
                    settings.scales[key].name,
                    OutcomeStatus.PARTIAL if key == "retail" else OutcomeStatus.SUCCESS,
                    "Тест",
                )
            )

    monkeypatch.setattr("shtrih_print_sync.ui.exchange.run_scales", exchange)
    try:
        page.upload_button.click()
        wait_for(lambda: page.job is None)
        assert (
            page.status.text()
            == "Выгрузка: полностью — 1, частично — 1, ошибок — 0. Не подготовлено: 1."
        )
        partial = page.scales.item(page.rows["retail"], 3)
        assert partial is not None and partial.text() == "Частично · Тест"
        assert page.history is not None
        assert {row[3] for row in page.history.recent() if row[2] == "sync"} == {
            OutcomeStatus.PARTIAL,
            OutcomeStatus.SUCCESS,
        }
        assert len(page.history.last_successes()) == 1
        excluded = page.scales.item(page.rows["other"], 3)
        assert excluded is not None and "Ошибка подготовки" in excluded.text()
    finally:
        page.executor.shutdown(wait=True)


def test_stale_retry_prepares_all_original_scales_instead_of_writing_old_prices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    storage = LocalSettings(tmp_path)
    config = _diagnostics_settings_data()
    scales = config["scales"]
    assert isinstance(scales, dict)
    scales["back"] = {**scales["front"], "port": 1112, "name": "back"}
    write_json(storage.path, config)
    page = ExchangePage(storage, None)
    preparations = []
    runs = []

    async def prepare(settings, keys, get_secret, *, trace):
        preparations.append(keys)
        price = 12990 if len(preparations) == 1 else 11990
        return {"retail": CatalogResult([Product(4, 1234, "Яблоки", price)], [])}

    def exchange(
        settings,
        keys,
        action,
        get_secret,
        on_progress,
        on_result,
        *,
        prepared,
        **kwargs,
    ):
        runs.append((keys, prepared["retail"].products[0].price_kopecks))
        for key in keys:
            on_result(
                Outcome(
                    key,
                    settings.scales[key].name,
                    OutcomeStatus.SUCCESS
                    if len(runs) > 1 or key == "front"
                    else OutcomeStatus.ERROR,
                    "Тест",
                )
            )

    monkeypatch.setattr("shtrih_print_sync.ui.exchange.prepare_upload", prepare)
    monkeypatch.setattr("shtrih_print_sync.ui.exchange.run_scales", exchange)
    try:
        page.select_all()
        page.upload_button.click()
        wait_for(lambda: page.job is None)
        page.session.snapshot_deadline = 0
        front = page.scales.item(page.rows["front"], 0)
        assert front is not None
        front.setCheckState(Qt.CheckState.Unchecked)
        page.show()
        page.retry_button.click()
        assert page.reports.confirm.isVisible()
        page.reports.back.click()
        assert runs == [(["front", "back"], 12990)]
        page.retry_button.click()
        page.reports.confirm.click()
        wait_for(lambda: page.job is None)
        assert preparations == [["front", "back"], ["front", "back"]]
        assert runs[-1] == (["front", "back"], 11990)
        assert page.selected_keys() == ["front", "back"]
    finally:
        page.executor.shutdown(wait=True)


def test_scale_group_only_selects_enabled_devices_until_upload_is_pressed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    storage = LocalSettings(tmp_path)
    config = _diagnostics_settings_data()
    scales = config["scales"]
    assert isinstance(scales, dict)
    scales["back"] = {**scales["front"], "port": 1112, "name": "back"}
    scales["off"] = {**scales["front"], "port": 1113, "enabled": False}
    config["scale_groups"] = {
        "counter": {"name": "Прилавок", "members": ["front", "off"]},
        "offline": {"name": "Отключённые", "members": ["off"]},
    }
    write_json(storage.path, config)
    page = ExchangePage(storage, None)
    writes: list[list[str]] = []

    async def prepare(settings, keys, get_secret, *, trace):
        assert keys == ["front"]
        return {"retail": CatalogResult([Product(4, 1234, "Яблоки", 12990)], [])}

    def exchange(settings, keys, action, get_secret, on_progress, on_result, **kwargs):
        writes.append(keys)
        on_result(Outcome("front", "front", OutcomeStatus.SUCCESS, "Тест"))

    monkeypatch.setattr("shtrih_print_sync.ui.exchange.prepare_upload", prepare)
    monkeypatch.setattr("shtrih_print_sync.ui.exchange.run_scales", exchange)
    try:
        assert page.selected_keys() == []
        found = page.scale_group.findData("counter")
        page.scale_group.setCurrentIndex(found)
        assert page.scale_group.currentText() == "Прилавок (1 из 2)"
        assert page.selected_keys() == ["front"]
        assert page.job is None and not writes
        page.upload_button.click()
        assert not page.scale_group.isEnabled()
        wait_for(lambda: page.job is None)
        assert writes == [["front"]]
        assert page.scale_group.currentData() == "counter"
        back = page.scales.item(page.rows["back"], 0)
        assert back is not None
        back.setCheckState(Qt.CheckState.Checked)
        assert page.scale_group.currentData() is None
        assert page.selected_keys() == ["front", "back"]

        page.scale_group.setCurrentIndex(page.scale_group.findData("offline"))
        assert page.selected_keys() == []
        assert not page.upload_button.isEnabled()
        assert "нет включённых весов" in page.status.text()
    finally:
        page.executor.shutdown(wait=True)


def test_price_policy_preserves_legacy_substitution_but_does_not_offer_it_to_new_profiles(
    qt: QApplication,
) -> None:
    policies = PricePolicyFields()
    legacy: dict[str, object] = {"upload_zero_price": True}
    try:
        policies.load(legacy)
        assert policies.missing.currentData() == "zero"
        assert policies.allow_zero.isChecked()
        assert not policies.allow_zero.isEnabled()
        policies.save_to(legacy)
        assert legacy["missing_price"] == "zero"
        assert "upload_zero_price" not in legacy

        policies.load({})
        assert policies.missing.findData("zero") == -1
        assert not policies.allow_zero.isChecked()
        assert policies.allow_zero.isEnabled()
    finally:
        policies.deleteLater()


def test_group_editor_keeps_saved_selection_until_user_removes_stale_group(
    qt: QApplication,
) -> None:
    directory = ProductGroupFields()
    existing = "00000000-0000-0000-0000-000000000001"
    missing = "00000000-0000-0000-0000-000000000002"
    try:
        directory.set_hierarchy_available(True)
        directory.load(
            {"product_groups": [existing, missing], "include_subgroups": True}
        )
        assert directory.selection() == ((existing, missing), True)
        directory.show_groups([(existing, "Фрукты / Яблоки")])
        assert directory.groups.count() == 2
        with pytest.raises(ValueError, match="Снимите отметки"):
            directory.selection()
        directory.groups.item(1).setCheckState(Qt.CheckState.Unchecked)
        assert directory.selection() == ((existing,), True)
        directory.limit.setChecked(False)
        assert directory.selection() == ((), False)
    finally:
        directory.deleteLater()


def test_sku_rule_is_visible_and_persisted_for_a_bound_sku_mapping(
    qt: QApplication,
) -> None:
    entity = "Catalog_Номенклатура"
    register = "InformationRegister_КодыТоваровSKU"
    schema = PublishedSchema(
        {
            entity: {
                "Ref_Key": "Edm.Guid",
                "Description": "Edm.String",
                "IsWeighted": "Edm.Boolean",
                "Price": "Edm.Decimal",
                "LabelText": "Edm.String",
            }
        },
        {
            register: {
                "SKU": "Edm.Int32",
                "Номенклатура_Key": "Edm.Guid",
                "Характеристика_Key": "Edm.Guid",
                "Партия_Key": "Edm.Guid",
            }
        },
    )
    existing: dict[str, object] = {
        "entity": entity,
        "source": "shop",
        "mapping": "sku_mapping",
        "name": "Description",
        "price": "Price",
        "product_key": "Ref_Key",
        "code_source": "unf_sku",
        "description_field": "LabelText",
        "filter": "IsWeighted eq true",
    }
    wizard = ProfileWizard()
    wizard.show()
    try:
        wizard.begin(schema, "Фрукты", existing=existing, fixed_mapping=True)
        rule = wizard.price_policies.missing_sku
        assert rule.isVisible() and rule.currentData() == "stop"
        rule.setCurrentIndex(rule.findData("skip"))
        assert wizard.has_changes
        _, draft = wizard.proposal()
        assert draft["missing_sku"] == "skip"
        assert draft["description_field"] == "LabelText"
        policy = wizard.price_policies.multiple_sku
        assert not policy.isVisible()
        assert "multiple_sku" not in draft
        legacy = dict(existing, exchange_rule="00000000-0000-0000-0000-000000000123")
        del legacy["code_source"]
        wizard.begin(schema, "Фрукты", existing=legacy, fixed_mapping=True)
        assert policy.isVisible() and not rule.isVisible()
        assert policy.currentData() == "assigned"
        policy.setCurrentIndex(policy.findData("stop"))
        assert wizard.has_changes
        assert wizard.proposal()[1]["multiple_sku"] == "stop"
        wizard.begin(schema, "Фрукты", existing=existing, fixed_mapping=True)
        assert not policy.isVisible()
        assert "multiple_sku" not in wizard.proposal()[1]
    finally:
        wizard.deleteLater()


def test_long_catalog_report_is_scrollable_without_blocking_navigation(
    tmp_path: Path, qt: QApplication
) -> None:
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    window = OperatorWindow(storage, None)
    window.show()
    try:
        window.nav_buttons[2].click()
        page = window.settings
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        report = "\n".join(f"Товар №{index}: не найден SKU." for index in range(40))
        page._show_read_error(report)
        qt.processEvents()
        assert page._operation_error.text() == report
        assert page._operation_error_area.verticalScrollBar().maximum() > 0
        assert page._tabs.isEnabled()
        page._set_error(page._operation_error, "")
        assert page._operation_error_area.isHidden()
    finally:
        window.discard_and_close()


def test_profile_wizard_fixed_mapping_preserves_mapping_and_business_edits(
    qt: QApplication,
) -> None:
    goods = "Catalog_Номенклатура"
    register = "InformationRegister_ЦеныНоменклатуры"
    retail = "00000000-0000-0000-0000-000000000001"
    product = "00000000-0000-0000-0000-000000000002"
    catalog_fields: Fields = {
        "Ref_Key": "Edm.Guid",
        "Parent_Key": "Edm.Guid",
        "IsFolder": "Edm.Boolean",
        "Description": "Edm.String",
        "IsWeighted": "Edm.Boolean",
        "PLU": "Edm.Int32",
        "Code": "Edm.Int32",
    }
    register_fields: Fields = {
        "Номенклатура_Key": "Edm.Guid",
        "Цена": "Edm.Decimal",
        "Характеристика_Key": "Edm.Guid",
        "ЕдиницаИзмерения": "Edm.String",
        "ЕдиницаИзмерения_Type": "Edm.String",
        "ВидЦены_Key": "Edm.Guid",
        "Period": "Edm.DateTime",
    }
    schema = PublishedSchema(
        {
            goods: catalog_fields,
            UNIT_CATALOG: {"Ref_Key": "Edm.Guid", "Code": "Edm.String"},
        },
        {register: register_fields},
        (NamedReference(retail, "Розничная"),),
    )
    kind_filter = f"ВидЦены_Key eq guid'{retail}'"
    existing: dict[str, object] = {
        "source": "shop",
        "mapping": "retail_mapping",
        "mapping_title": "Основные поля",
        "entity": goods,
        "filter": "IsWeighted eq true",
        "plu": "PLU",
        "code": "Code",
        "name": "Description",
        "long_names": "shorten",
        "product_key": "Ref_Key",
        "prices": {
            "entity": register,
            "product_key": "Номенклатура_Key",
            "value": "Цена",
            "period": "Period",
            "filter": kind_filter,
        },
        "price_kind_title": "Устаревшая",
        "selected_products": [product],
    }
    wizard = ProfileWizard()
    wizard.show()
    try:
        wizard.begin(
            schema,
            "Фрукты",
            existing=existing,
            source_id="shop",
            source_title="Магазин",
            can_change_source=True,
            fixed_mapping=True,
        )
        assert not wizard.source_change.isVisible()
        assert "Магазин" in wizard.source_label.text()
        assert wizard.mapping_context.text() == "Сопоставление полей: Основные поля"
        assert wizard.open_source.isVisible()
        for control in (
            wizard.catalog,
            wizard.use_sku,
            wizard.goods_mapping,
            wizard.goods["plu"],
            wizard.goods["code"],
            wizard.goods["name"],
            wizard.price_mode,
            wizard.inline_price,
            wizard.register,
            wizard.latest_price,
            wizard.price_mapping,
            wizard.external["price_value"],
            wizard.exchange_rule,
        ):
            assert not control.isVisible()
        assert wizard.goods["weight"].isVisible()
        assert wizard.price_kind.isVisible()
        assert wizard.custom_prices.isEnabled()
        wizard.custom_goods.setText("IsWeighted eq true and Description ne ''")
        wizard.custom_prices.setText("Цена gt 0")
        wizard.price_kind.setCurrentIndex(0)
        wizard.shorten_names.setChecked(False)
        _, draft = wizard.proposal()
        assert draft["source"] == "shop"
        assert draft["mapping"] == "retail_mapping"
        assert draft["entity"] == goods
        assert draft["name"] == "Description"
        assert draft["plu"] == "PLU"
        assert draft["code"] == "Code"
        assert draft["product_key"] == "Ref_Key"
        assert draft["filter"] == "IsWeighted eq true and Description ne ''"
        assert draft["selected_products"] == [product]
        assert "long_names" not in draft and "price_kind_title" not in draft
        assert "mapping_title" not in draft
        assert draft["prices"] == {
            "entity": register,
            "product_key": "Номенклатура_Key",
            "value": "Цена",
            "period": "Period",
            "filter": "Цена gt 0",
        }
        wizard.price_kind.setCurrentIndex(wizard.price_kind.findData(retail))
        wizard.custom_prices.clear()
        _, priced = wizard.proposal()
        priced_prices = priced["prices"]
        assert isinstance(priced_prices, dict)
        assert priced_prices["filter"] == kind_filter
        assert priced["price_kind_title"] == "Розничная"

        group = "00000000-0000-0000-0000-000000000003"
        groups = wizard.product_groups
        assert groups.isVisible()
        groups.limit.setChecked(True)
        groups.show_groups([(group, "Фрукты / Яблоки")])
        groups.groups.item(0).setCheckState(Qt.CheckState.Checked)
        groups.include_subgroups.setChecked(True)
        _, grouped = wizard.proposal()
        assert grouped["product_groups"] == [group]
        assert grouped["include_subgroups"] is True
        assert grouped["selected_products"] == [product]
        groups.limit.setChecked(False)
        assert "product_groups" not in wizard.proposal()[1]

        del register_fields["ЕдиницаИзмерения_Type"]
        wizard.begin(
            schema, "Фрукты", existing=existing, source_id="shop", fixed_mapping=True
        )
        with pytest.raises(ValueError, match="ЕдиницаИзмерения_Type"):
            wizard.proposal()

        broken = dict(existing, entity="Catalog_Отсутствует")
        wizard.begin(
            schema,
            "Фрукты",
            existing=broken,
            source_id="shop",
            fixed_mapping=True,
        )
        assert wizard.fixed_warning.isVisible()
        assert "не найден справочник" in wizard.fixed_warning.text()
        with pytest.raises(ValueError, match="не найден справочник"):
            wizard.proposal()
    finally:
        wizard.close()
        wizard.deleteLater()


def test_unf_wizard_previews_selected_price_before_saving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    goods = "Catalog_Номенклатура"
    register = "InformationRegister_ЦеныНоменклатуры"
    kinds = "Catalog_ВидыЦен"
    retail = "00000000-0000-0000-0000-000000000001"
    product = "00000000-0000-0000-0000-000000000002"
    other = "00000000-0000-0000-0000-000000000003"
    weight_filter = "Весовой eq true and DeletionMark eq false"
    fields = {
        goods: {
            "Ref_Key": "Guid",
            "Description": "String",
            "Весовой": "Boolean",
            "DeletionMark": "Boolean",
            "ПЛУ": "Int32",
            "КодДляЭтикетки": "Int32",
        },
        register: {
            "Seq": "Int32",
            "Номенклатура_Key": "Guid",
            "ВидЦены_Key": "Guid",
            "Цена": "Decimal",
            "Характеристика_Key": "Guid",
            "ЕдиницаИзмерения": "String",
            "ЕдиницаИзмерения_Type": "String",
        },
        UNIT_CATALOG: {"Ref_Key": "Guid", "Code": "String"},
        kinds: {"Ref_Key": "Guid", "Description": "String"},
    }
    definitions = []
    for index, (entity, properties) in enumerate(fields.items()):
        key = next(iter(properties))
        tags = "".join(
            f'<Property Name="{name}" Type="Edm.{kind}"/>'
            for name, kind in properties.items()
        )
        definitions.append(
            f'<EntityType Name="Type{index}"><Key><PropertyRef Name="{key}"/></Key>{tags}</EntityType>'
            f'<EntitySet Name="{entity}" EntityType="Type{index}"/>'
        )
    metadata = f"<Schema>{''.join(definitions)}</Schema>"
    kilo = "00000000-0000-0000-0000-000000000166"
    base_price = {
        "Характеристика_Key": EMPTY_GUID,
        "ЕдиницаИзмерения": kilo,
        "ЕдиницаИзмерения_Type": f"StandardODATA.{UNIT_CATALOG}",
    }
    rows = {
        UNIT_CATALOG: [{"Ref_Key": kilo, "Code": "166"}],
        goods: [
            {
                "Ref_Key": product,
                "Description": "Яблоки",
                "ПЛУ": 4,
                "КодДляЭтикетки": 1234,
            },
            {
                "Ref_Key": other,
                "Description": "Груши",
                "ПЛУ": 5,
                "КодДляЭтикетки": 1235,
            },
        ],
        kinds: [{"Ref_Key": retail, "Description": "Розничная"}],
        register: [
            {**base_price, "Seq": 1, "Номенклатура_Key": product, "Цена": "129.90"},
            {**base_price, "Seq": 2, "Номенклатура_Key": retail, "Цена": "12.00"},
            {**base_price, "Seq": 3, "Номенклатура_Key": retail, "Цена": "13.00"},
        ],
    }
    expected_price_filter = f"ВидЦены_Key eq guid'{retail}'"

    class SourceHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            url = urlsplit(self.path)
            path = unquote(url.path).split("/")
            resource = path[-1]
            if resource == "$metadata":
                body = metadata
            else:
                entity = path[-2] if resource == "$count" else resource
                query = parse_qs(url.query)
                product_filter = f"Номенклатура_Key eq guid'{product}'"
                both = f"{product_filter} or Номенклатура_Key eq guid'{other}'"
                if entity == register and query.get("$filter") not in (
                    [f"({expected_price_filter}) and ({product_filter})"],
                    [f"({expected_price_filter}) and ({both})"],
                ):
                    self.send_error(400)
                    return
                data_rows = rows[entity]
                if entity == goods:
                    filters = query.get("$filter")
                    if filters == [
                        f"({weight_filter}) and (Ref_Key eq guid'{product}')"
                    ]:
                        data_rows = data_rows[:1]
                    elif filters != [weight_filter]:
                        self.send_error(400)
                        return
                body = (
                    str(len(data_rows))
                    if resource == "$count"
                    else json.dumps({"value": data_rows})
                )
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    secrets: dict[tuple[str, str], str] = {}
    vault = SimpleNamespace(
        get_password=lambda service, user: secrets.get((service, user)),
        set_password=lambda service, user, secret: secrets.__setitem__(
            (service, user), secret
        ),
    )
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring", lambda: vault
    )
    storage = LocalSettings(tmp_path)
    window = OperatorWindow(storage, History(tmp_path / "wizard.sqlite3"))
    window.show()
    with ThreadingHTTPServer(("127.0.0.1", 0), SourceHandler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            assert window.exchange.setup_section == "source"
            window.exchange.settings_button.click()
            page = window.settings
            page.auth._auth_password.setText("test-password")
            page.auth._auth_confirm.setText("test-password")
            page.auth._auth_button.click()
            assert "1С: Не настроено" in page._setup_route.text()
            page.sources._source_button.click()
            page.sources._source_url.setText(
                f"http://127.0.0.1:{server.server_port}/demo"
            )
            page.sources._source_user.setText("reader")
            page.sources._source_password.setText("test-secret")
            assert page.sources._source_timezone.text() == "Europe/Moscow"
            page.sources._source_timezone.clear()
            page.sources._source_check.click()
            wait_for(lambda: not window.settings_busy)
            assert page._tabs.currentIndex() == page._source_tab
            assert page.profiles._wizard.isHidden()
            assert not storage.path.exists()
            assert "1С отвечает" in page.sources._connection_result.text()
            page.sources._save_source()
            assert "1С: Проверено" in page._setup_route.text()
            raw_settings = storage.read()
            assert "source" not in raw_settings
            raw_sources = section(raw_settings.get("sources"), "sources")
            [(source_id, raw_source_value)] = raw_sources.items()
            raw_source = section(raw_source_value, f"sources.{source_id}")
            assert raw_source["url"] == f"http://127.0.0.1:{server.server_port}/demo"
            assert raw_source["timezone"] == "Europe/Moscow"
            assert raw_settings["profiles"] == {}
            assert raw_settings.get("mappings", {}) == {}
            assert (
                parse_settings(raw_settings).sources[source_id].timezone
                == "Europe/Moscow"
            )
            assert window.exchange.setup_section == "source"
            page.sources._mapping_add.click()
            wait_for(
                lambda: (
                    page.sources._mapping_dialog is not None
                    and not window.settings_busy
                )
            )
            mapping_dialog = page.sources._mapping_dialog
            assert mapping_dialog is not None
            mapping_dialog.title_edit.setText("Основные поля")
            mapping_dialog.price_mode.setCurrentIndex(1)
            mapping_dialog.save_button.click()
            wait_for(
                lambda: (
                    page.sources._mapping_dialog is None and not window.settings_busy
                )
            )
            raw_settings = storage.read()
            raw_mappings = section(raw_settings.get("mappings"), "mappings")
            [(mapping_id, expected_mapping)] = raw_mappings.items()
            mapping_raw = section(expected_mapping, f"mappings.{mapping_id}")
            assert mapping_raw["source"] == source_id
            assert mapping_raw["title"] == "Основные поля"
            assert mapping_raw["entity"] == goods
            assert mapping_raw["plu"] == "ПЛУ"
            assert mapping_raw["code"] == "КодДляЭтикетки"
            assert mapping_raw["name"] == "Description"
            assert mapping_raw["product_key"] == "Ref_Key"
            assert mapping_raw["prices"] == {
                "entity": register,
                "product_key": "Номенклатура_Key",
                "value": "Цена",
            }
            assert raw_settings["profiles"] == {}
            assert window.exchange.setup_section == "profiles"
            page.open_section("profiles")
            monkeypatch.setattr(page.profiles, "_choose_source", lambda *_: source_id)
            page.profiles._profile_wizard_button.click()
            wait_for(lambda: not window.settings_busy)
            wizard = page.profiles._wizard
            assert wizard.isVisible()
            window.resize(660, 360)
            assert_visible_button(wizard.next)
            assert wizard.catalog.currentData() == goods
            assert wizard.register.currentData() == register
            assert wizard.price_kind.itemText(1) == "Розничная"
            wizard.price_kind.setCurrentIndex(1)
            policies = wizard.price_policies
            assert policies.missing.currentData() == "stop"
            assert policies.missing.findData("zero") == -1
            assert not policies.allow_zero.isChecked()
            assert policies.wrong_unit.currentData() == "stop"
            policies.missing.setCurrentIndex(policies.missing.findData("skip"))
            wizard.next.click()
            wait_for(lambda: not window.settings_busy)
            assert wizard.preview.skipped.count() == 1
            assert "Груши" in wizard.preview.skipped.item(0).text()
            assert_visible_button(wizard.confirm)
            assert_visible_button(wizard.back)
            QTest.keyClick(wizard.back, Qt.Key.Key_Space)
            assert_visible_button(wizard.next)
            policies.allow_zero.setChecked(True)
            policies.wrong_unit.setCurrentIndex(policies.wrong_unit.findData("skip"))
            wizard.next.click()
            wait_for(lambda: not window.settings_busy)
            assert wizard.preview.skipped.count() == 1
            wizard.back.click()
            rows[register].append(
                {**base_price, "Seq": 4, "Номенклатура_Key": other, "Цена": "0.00"}
            )
            wizard.next.click()
            wait_for(lambda: not window.settings_busy)
            assert wizard.preview.skipped.count() == 0
            assert wizard.table.item(1, 2).text() == "0,00 ₽"
            assert "С ценой 0,00 ₽/кг: 1." in wizard.preview.summary.text()
            wizard.back.click()
            wizard.assortment_mode.setCurrentIndex(
                wizard.assortment_mode.findData("exclude")
            )
            wizard.load_products.click()
            wait_for(lambda: not window.settings_busy)
            assert wizard.product_list.count() == 2
            wizard.product_search.setText("груш")
            assert wizard.product_list.count() == 1
            item = wizard.product_list.item(0)
            assert item is not None
            item.setCheckState(Qt.CheckState.Checked)
            wizard.product_search.setText("ябл")
            assert wizard.product_list.count() == 1
            wizard.product_search.clear()
            assert wizard.next.isVisible()
            wizard.next.click()
            wait_for(lambda: not window.settings_busy)
            name = wizard.table.item(0, 3)
            assert name is not None and name.text() == "Яблоки"
            price = wizard.table.item(0, 2)
            assert price is not None and price.text() == "129,90 ₽"
            assert register in wizard.review_sources.text()
            assert "Розничная" in wizard.review_sources.text()
            assert wizard.back.isVisible() and not wizard.mapping.isVisible()
            assert not wizard.confirm.isEnabled()
            assert storage.read()["profiles"] == {}
            wizard.agreed.setChecked(True)
            assert wizard.confirm.isEnabled()
            wizard.back.click()
            assert not wizard.confirm.isEnabled()
            wizard.profile_name.setText("retail_new")
            wizard.next.click()
            wait_for(lambda: not window.settings_busy)
            wizard.agreed.setChecked(True)
            page._persist(mappings={mapping_id: {**expected_mapping, "name": "Alias"}})
            wizard.confirm.click()
            assert "Сопоставление полей изменилось" in page._operation_error.text()
            assert storage.read()["profiles"] == {}
            assert not wizard.confirm.isEnabled()
            page._persist(mappings={mapping_id: expected_mapping})
            wizard.next.click()
            wait_for(lambda: not window.settings_busy)
            wizard.agreed.setChecked(True)
            wizard.confirm.click()
            raw_settings = storage.read()
            raw_profiles = section(raw_settings.get("profiles"), "profiles")
            [(key, saved_raw_value)] = raw_profiles.items()
            saved_raw = section(saved_raw_value, f"profiles.{key}")
            assert saved_raw["source"] == source_id
            assert saved_raw["mapping"] == mapping_id
            raw_mappings = section(raw_settings.get("mappings"), "mappings")
            assert raw_mappings == {mapping_id: expected_mapping}
            [(saved_key, saved)] = parse_settings(raw_settings).profiles.items()
            assert saved_key == key
            assert saved.source_id == source_id
            assert saved.mapping_id == mapping_id
            assert window.exchange.setup_section == "scales"
            assert saved.title == "retail_new"
            assert saved.missing_price is MissingPrice.SKIP
            assert saved.allow_zero_price
            assert saved.selected_products is None
            assert saved.excluded_products == (other,)
            assert saved.price_kind_title == "Розничная"
            assert (
                saved.prices is not None
                and saved.prices.filter == expected_price_filter
                and saved.prices.skip_wrong_unit
            )
            page.profiles._profile_edit_button.click()
            wait_for(lambda: not window.settings_busy)
            assert wizard.isVisible()
            assert policies.missing.currentData() == "skip"
            assert policies.allow_zero.isChecked()
            assert policies.wrong_unit.currentData() == "skip"
            title, edited = wizard.proposal()
            assert title == "retail_new"
            assert edited["mapping"] == mapping_id
            assert edited["excluded_products"] == [other]
            wizard.profile_name.setText("Фрукты для кассы")
            with monkeypatch.context() as dialog:
                dialog.setattr(
                    "shtrih_print_sync.ui.settings.profiles.question",
                    lambda *args, **kwargs: False,
                )
                page.profiles._request_cancel_wizard()
            assert wizard.isVisible()
            assert wizard.profile_name.text() == "Фрукты для кассы"
            wizard.next.click()
            wait_for(lambda: not window.settings_busy)
            wizard.agreed.setChecked(True)
            wizard.confirm.click()
            edited_saved = parse_settings(storage.read()).profiles[key]
            assert edited_saved.title == "Фрукты для кассы"
            assert edited_saved.mapping_id == mapping_id
            assert "Ассортимент: Проверено" in page._setup_route.text()
            page.profiles._profile_copy.click()
            profiles = parse_settings(storage.read()).profiles
            (copy_id,) = profiles.keys() - {key}
            assert profiles[copy_id] == replace(
                profiles[key], title="Фрукты для кассы — копия"
            )
            assert profiles[copy_id].mapping_id == mapping_id
            assert section(storage.read().get("mappings"), "mappings") == {
                mapping_id: expected_mapping
            }
            assert "Ассортимент: Сохранено" in page._setup_route.text()
            page.profiles._open_profile_form(copy_id)
            assert page.profiles._profile_mapping.currentData() == mapping_id
            manual_policies = page.profiles._profile_price_policies
            assert manual_policies.missing.currentData() == "skip"
            assert manual_policies.allow_zero.isChecked()
            assert manual_policies.wrong_unit.currentData() == "skip"
            manual_policies.missing.setCurrentIndex(
                manual_policies.missing.findData("stop")
            )
            page.profiles._save_profile()
            manual = parse_settings(storage.read()).profiles[copy_id]
            assert manual.missing_price is MissingPrice.STOP
            assert manual.allow_zero_price
            assert manual.excluded_products == (other,)
            assert manual.mapping_id == mapping_id
            assert manual.prices is not None and manual.prices.skip_wrong_unit
            page.open_section("source")
            page._select_key(page.sources._mapping_list, mapping_id)
            assert page.sources._mapping_delete.isEnabled()
            with monkeypatch.context() as dialog:
                dialog.setattr(
                    page,
                    "_confirm_removal",
                    lambda *args: True,
                )
                page.sources._mapping_delete.click()
            assert "использу" in page.sources._mapping_error.text()
            assert "Фрукты для кассы" in page.sources._mapping_error.text()
            assert section(storage.read().get("mappings"), "mappings") == {
                mapping_id: expected_mapping
            }
            assert "test-secret" not in storage.path.read_text(encoding="utf-8")
            assert [
                widget for widget in qt.topLevelWidgets() if widget.isVisible()
            ] == [window]
        finally:
            wait_for(lambda: not window.settings_busy)
            window.discard_and_close()
            server.shutdown()
            worker.join()


def test_admin_manages_scale_groups_without_removing_member_scales(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: SimpleNamespace(get_password=lambda *_: "test-secret"),
    )
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    config = _diagnostics_settings_data()
    scales = config["scales"]
    assert isinstance(scales, dict)
    scales["off"] = {**scales["front"], "port": 1112, "enabled": False}
    write_json(storage.path, config)
    window = OperatorWindow(storage, None)
    window.show()
    try:
        window.nav_buttons[2].click()
        page = window.settings
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        page._tabs.setCurrentIndex(page._scales_tab)
        assert page.scales._scale_groups_button.isEnabled()
        page.scales._scale_groups_button.click()
        assert (
            page._groups_scroll.isVisible() and page._groups_scroll.window() is window
        )
        assert qt.activeModalWidget() is None
        page.scale_groups._scale_group_name.setText("Прилавок")
        for key in ("front", "off"):
            page.scale_groups._scale_group_member_boxes[key].setChecked(True)
        assert page.dirty and page.scale_groups.back.text() == "Отмена"
        page.scale_groups._scale_group_save.click()
        assert not page.dirty and page.scale_groups.back.text() == "Назад"
        (group_id,) = parse_settings(storage.read()).scale_groups
        assert window.exchange.scale_group.findData(group_id) > 0

        page.scale_groups._scale_group_name.setText("Зал")
        page.scale_groups._scale_group_save.click()
        group = parse_settings(storage.read()).scale_groups[group_id]
        assert group.name == "Зал"
        assert group.members == ("front", "off")

        page.scale_groups._scale_group_new.click()
        page.scale_groups._scale_group_name.setText("зал")
        page.scale_groups._scale_group_save.click()
        assert (
            "название уже используется" in page.scale_groups._scale_group_error.text()
        )
        assert list(parse_settings(storage.read()).scale_groups) == [group_id]

        page.scale_groups.back.click()
        assert page._scales_scroll.isVisible()
        monkeypatch.setattr(page, "_confirm_removal", lambda _message: True)
        page._select_key(page.scales._scale_list, "off")
        page.scales._remove_scale()
        assert parse_settings(storage.read()).scale_groups[group_id].members == (
            "front",
        )

        page.scales._scale_groups_button.click()
        page._select_key(page.scale_groups._scale_group_list, group_id)
        page.scale_groups._scale_group_delete.click()
        saved = parse_settings(storage.read())
        assert not saved.scale_groups
        assert list(saved.scales) == ["front"]
        assert window.exchange.scale_group.findData(group_id) == -1
    finally:
        window.discard_and_close()
    assert qt.activeModalWidget() is None


def _canonical_two_source_config() -> dict[str, object]:
    fields = {
        "entity": "Catalog_Goods",
        "plu": "PLU",
        "code": "Code",
        "name": "Description",
        "price": "Price",
    }
    return {
        "sources": {
            "shop": {
                "title": "Магазин",
                "url": "https://shop.example.com/base",
                "timezone": "Europe/Moscow",
                "username_env": "shop_user",
                "password_env": "shop_password",
            },
            "warehouse": {
                "title": "Склад",
                "url": "https://warehouse.example.com/base",
                "username_env": "warehouse_user",
                "password_env": "warehouse_password",
            },
        },
        "mappings": {
            "shop_mapping": {"source": "shop", "title": "Поля магазина", **fields},
            "warehouse_mapping": {
                "source": "warehouse",
                "title": "Поля склада",
                **fields,
            },
        },
        "profiles": {
            "retail": {
                "source": "shop",
                "mapping": "shop_mapping",
                "title": "Прилавок",
                "filter": "IsWeighted eq true",
            },
            "stock": {
                "source": "warehouse",
                "mapping": "warehouse_mapping",
                "title": "Складской",
                "filter": "IsWeighted eq true",
            },
        },
        "scales": {
            "front": {
                "name": "front",
                "host": "127.0.0.1",
                "port": 1111,
                "profile": "retail",
                "password_env": "front",
            },
        },
    }


def _vault(secrets: dict[str, str]) -> SimpleNamespace:
    return SimpleNamespace(
        get_password=lambda service, _user: secrets.get(service),
        set_password=lambda service, _user, value: secrets.__setitem__(service, value),
        delete_password=lambda service, _user: secrets.pop(service, None),
    )


def test_admin_multiple_sku_defaults_save_and_invalidate_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    secrets = {
        f"shtrih-print-sync:{key}": "test"
        for key in (
            "shop_user",
            "shop_password",
            "warehouse_user",
            "warehouse_password",
            "front",
        )
    }
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: _vault(secrets),
    )
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    data = _canonical_two_source_config()
    mappings = data["mappings"]
    assert isinstance(mappings, dict)
    mapping = mappings["shop_mapping"]
    del mapping["plu"], mapping["code"]
    mapping.update(
        product_key="Ref_Key", exchange_rule="00000000-0000-0000-0000-000000000033"
    )
    write_json(storage.path, data)
    window = OperatorWindow(storage, None)
    window.show()
    try:
        window.nav_buttons[2].click()
        page = window.settings
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        page.open_section("profiles")
        page.profiles._open_profile_form("retail")
        option = page.profiles._profile_price_policies.multiple_sku
        assert option.isVisible() and option.currentData() == "assigned"
        page.service.checked_profiles.add("retail")
        option.setCurrentIndex(option.findData("stop"))
        page.profiles._save_profile()
        assert page.profiles._profile_form.isHidden(), (
            page.profiles._profile_error.text()
        )
        assert "retail" not in page.service.checked_profiles
        assert parse_settings(storage.read()).profiles["retail"].multiple_sku == "stop"
        page.profiles._open_profile_form("retail")
        assert option.currentData() == "stop"
        option.setCurrentIndex(option.findData("assigned"))
        page.profiles._cancel_profile()
        page.profiles._open_profile_form(None)
        page.profiles._profile_source.setCurrentIndex(
            page.profiles._profile_source.findData("shop")
        )
        page.profiles._profile_mapping.setCurrentIndex(
            page.profiles._profile_mapping.findData("shop_mapping")
        )
        assert option.isVisible() and option.currentData() == "stop"
        page.profiles._cancel_profile()
    finally:
        window.close()
        window.deleteLater()


def test_admin_can_repair_invalid_timezone_type(tmp_path, monkeypatch, qt):
    secrets = {
        f"shtrih-print-sync:{key}": "1234"
        for key in (
            "shop_user",
            "shop_password",
            "warehouse_user",
            "warehouse_password",
            "front",
        )
    }
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: _vault(secrets),
    )
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    config = _canonical_two_source_config()
    sources = config["sources"]
    assert isinstance(sources, dict)
    sources["warehouse"]["timezone"] = 42
    write_json(storage.path, config)
    window = OperatorWindow(storage, None)
    window.show()
    try:
        window.nav_buttons[2].click()
        page = window.settings
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        page.open_section("source")
        page._select_key(page.sources._source_list, "warehouse")
        page.sources._source_button.click()
        assert page.sources._source_timezone.isVisible()
        assert page.sources._source_timezone.text() != "Europe/Moscow"
        page.sources._save_source()
        assert storage.read() == config
        page.sources._source_timezone.setText("Asia/Omsk")
        page.sources._save_source()
        assert (
            parse_settings(storage.read()).sources["warehouse"].timezone == "Asia/Omsk"
        )
    finally:
        window.discard_and_close()
        window.deleteLater()


def test_admin_two_sources_show_labels_and_preview_uses_profile_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    secrets = {
        "shtrih-print-sync:shop_user": "shop-login",
        "shtrih-print-sync:shop_password": "shop-secret",
        "shtrih-print-sync:warehouse_user": "warehouse-login",
        "shtrih-print-sync:warehouse_password": "warehouse-secret",
        "shtrih-print-sync:front": "1234",
    }
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: _vault(secrets),
    )
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    write_json(storage.path, _canonical_two_source_config())
    window = OperatorWindow(storage, None)
    window.show()
    try:
        window.nav_buttons[2].click()
        page = window.settings
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        page.open_section("source")

        assert [
            page.sources._source_list.item(row).text()
            for row in range(page.sources._source_list.count())
        ] == [
            "Магазин — https://shop.example.com/base",
            "Склад — https://warehouse.example.com/base",
        ]
        page._select_key(page.sources._source_list, "warehouse")
        assert page.sources._source_label.text() == (
            "Выбран: Склад — https://warehouse.example.com/base"
        )
        page.sources._source_button.click()
        assert page.sources._source_id_view.text() == "warehouse"
        assert page.sources._source_title_edit.text() == "Склад"
        assert page.sources._source_url.text() == "https://warehouse.example.com/base"
        assert page.sources._source_timezone.text() == "Europe/Moscow"
        page.sources._cancel_source()

        page._select_key(page.sources._source_list, "shop")
        page.sources._source_button.click()
        assert page.sources._source_id_view.text() == "shop"
        assert page.sources._source_title_edit.text() == "Магазин"
        assert page.sources._source_url.text() == "https://shop.example.com/base"
        assert page.sources._source_timezone.text() == "Europe/Moscow"
        page.sources._source_title_edit.setText("Магазин у дома")
        page.sources._save_source()
        raw = storage.read()
        assert "source" not in raw
        raw_sources = section(raw.get("sources"), "sources")
        assert set(raw_sources) == {"shop", "warehouse"}
        shop_raw = section(raw_sources.get("shop"), "sources.shop")
        warehouse_raw = section(raw_sources.get("warehouse"), "sources.warehouse")
        assert shop_raw["title"] == "Магазин у дома"
        assert warehouse_raw["title"] == "Склад"
        assert shop_raw["username_env"] == "shop_user"
        assert shop_raw["password_env"] == "shop_password"
        assert warehouse_raw["username_env"] == "warehouse_user"
        assert warehouse_raw["password_env"] == "warehouse_password"
        raw_profiles = section(raw.get("profiles"), "profiles")
        assert (
            section(raw_profiles.get("retail"), "profiles.retail")["source"] == "shop"
        )
        assert section(raw_profiles.get("stock"), "profiles.stock")["source"] == (
            "warehouse"
        )
        assert page.sources._source_list.item(0).text() == (
            "Магазин у дома — https://shop.example.com/base"
        )

        preview_calls: list[tuple[str, str, str, str]] = []

        async def preview(source, profile, get_secret, **kwargs):
            preview_calls.append(
                (
                    f"{source.server}/{source.publication}",
                    profile.source_id,
                    get_secret(source.username_env),
                    get_secret(source.password_env),
                )
            )
            return CatalogResult([Product(4, 1234, "Груши", 19990)], [])

        monkeypatch.setattr(
            "shtrih_print_sync.ui.settings.profiles.preview_catalog", preview
        )
        page.open_section("profiles")
        page._select_key(page.sources._source_list, "shop")
        page._select_key(page.profiles._profile_list, "stock")
        page.profiles._profile_open_source.click()
        assert page._tabs.currentIndex() == page._source_tab
        assert page.sources._selected_source_id() == "warehouse"
        assert page.sources._selected_mapping_id() == "warehouse_mapping"
        assert storage.read() == raw

        page.open_section("profiles")
        page.profiles._open_profile_form("stock")
        filter_edit = page.profiles._profile_edits["filter"]
        draft = "IsWeighted eq true and DeletionMark eq false"
        filter_edit.setText(draft)
        page.profiles._profile_open_source_form.click()
        assert page._tabs.currentIndex() == page._source_tab
        assert page.sources._selected_mapping_id() == "warehouse_mapping"
        page._tabs.setCurrentIndex(page._profiles_tab)
        assert filter_edit.isVisible() and filter_edit.text() == draft
        assert storage.read() == raw
        page.profiles._cancel_profile()

        page.profiles._preview_button.click()
        wait_for(lambda: not window.settings_busy)
        assert preview_calls[-1] == (
            "https://warehouse.example.com/base",
            "warehouse",
            "warehouse-login",
            "warehouse-secret",
        )
        assert page.profiles._preview_box.isVisible()

        page._select_key(page.sources._source_list, "warehouse")
        page._select_key(page.profiles._profile_list, "retail")
        page.profiles._preview_button.click()
        wait_for(lambda: not window.settings_busy)
        assert preview_calls[-1] == (
            "https://shop.example.com/base",
            "shop",
            "shop-login",
            "shop-secret",
        )
    finally:
        wait_for(lambda: not window.settings_busy)
        window.discard_and_close()


def test_admin_scale_map_routes_saved_bindings_without_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    secrets: dict[str, str] = {}
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: _vault(secrets),
    )
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    write_json(storage.path, _canonical_two_source_config())
    before = storage.path.read_bytes()

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Маршрут карты не должен обращаться к внешним данным.")

    for name in (
        "scales.check_scale",
        "scales.plan_scales",
        "profiles.preview_catalog",
    ):
        monkeypatch.setattr(f"shtrih_print_sync.ui.settings.{name}", forbidden)
    window = OperatorWindow(storage, None)
    window.show()
    try:
        window.nav_buttons[2].click()
        page = window.settings
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        page.open_section("scales")
        page._select_key(page.sources._source_list, "warehouse")
        assert page.sources._selected_source_id() == "warehouse"
        page._map_button.click()
        assert page._map_page is not None and page._map_page.window() is window
        assert not page._editor.isVisible()
        entry = page._map_page.selected_entry
        assert entry is not None
        page._map_page.open_source_button.click()
        assert page._tabs.currentIndex() == page._source_tab
        assert page.sources._selected_source_id() == "shop"
        assert page.sources._source_label.text() == (
            "Выбран: Магазин — https://shop.example.com/base"
        )
        planned: list[str | None] = []
        monkeypatch.setattr(
            page.scales,
            "_run_write_plan",
            lambda **kwargs: planned.append(
                page._selected_key(page.scales._scale_list)
            ),
        )
        page._map_button.click()
        assert page._map_page is not None and page._map_page.selected_entry == entry
        page._map_page.plan_button.click()
        assert page._tabs.currentIndex() == page._scales_tab
        assert page._selected_key(page.scales._scale_list) == "front"
        assert planned == ["front"]
        assert (
            entry.id,
            entry.scale,
            entry.source,
            entry.assortment,
            entry.mapping_title,
        ) == ("front", "front", "Магазин", "Прилавок", "Поля магазина")
        assert entry.enabled
        saved = parse_settings(storage.read())
        assert saved.scales["front"].profile == "retail"
        assert saved.profiles["retail"].source_id == "shop"
        assert saved.profiles["retail"].mapping_id == "shop_mapping"
        assert storage.path.read_bytes() == before
    finally:
        wait_for(lambda: not window.settings_busy)
        window.discard_and_close()


@pytest.mark.parametrize("scenario", ["edited", "reverted", "closed"])
def test_mapping_check_waits_for_previous_read(tmp_path, monkeypatch, qt, scenario):
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    write_json(storage.path, _canonical_two_source_config())
    gate = Event()
    started = Event()
    calls = []

    async def sample(db, proposal):
        calls.append(proposal["title"])
        if len(calls) == 1:
            started.set()
            assert gate.wait(timeout=10)
            if scenario != "edited":
                raise ValueError("Ошибка старой проверки")
            return "Старый ответ"
        return "Новый ответ"

    monkeypatch.setattr(
        "shtrih_print_sync.ui.settings.sources.open_source", lambda *_: nullcontext()
    )
    monkeypatch.setattr("shtrih_print_sync.ui.settings.sources.sample_mapping", sample)
    window = OperatorWindow(storage, None)
    window.show()
    page = window.settings
    schema = PublishedSchema(
        {
            "Catalog_Goods": {
                "Description": "Edm.String",
                "PLU": "Edm.Int32",
                "Code": "Edm.Int32",
                "Price": "Edm.Decimal",
            }
        },
        {},
    )

    def open_dialog():
        page.sources._show_mapping_form(
            schema, "shop_mapping", "shop", page.service.mappings["shop_mapping"]
        )
        dialog = page.sources._mapping_dialog
        assert dialog is not None
        return dialog

    def draft_status():
        check = page.sources._mapping_draft_check
        return check[0] if check is not None else None

    try:
        window.nav_buttons[2].click()
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        monkeypatch.setattr(page, "_snapshot_secrets", lambda: lambda _: "test")
        dialog = open_dialog()
        original = dialog.title_edit.text()
        dialog.check_button.click()
        wait_for(started.is_set)
        assert page._running and dialog.title_edit.isEnabled()
        if scenario == "closed":
            dialog.reject()
            assert page.sources._mapping_dialog is None
        else:
            dialog.title_edit.setText("Правка")
            if scenario == "reverted":
                dialog.title_edit.setText(original)
            assert not dialog.check_button.isEnabled()
            assert not dialog.save_button.isEnabled()
            assert "Дождитесь" in dialog.sample_success.text()
            dialog.check_button.click()
            dialog.save_button.click()
            assert page.sources._mapping_dialog is dialog
        gate.set()
        wait_for(lambda: not page._running)
        assert calls == [original]
        assert not page.sources._mapping_error.text()
        assert not page._status.text()
        assert draft_status() is None
        if scenario == "closed":
            dialog = open_dialog()
        assert dialog.check_button.isEnabled() and dialog.save_button.isEnabled()
        assert not dialog.sample_error.text()
        assert "Старый ответ" not in dialog.sample_success.text()
        dialog.check_button.click()
        wait_for(lambda: not page._running)
        assert calls == [original, dialog.title_edit.text()]
        assert dialog.sample_success.text() == "Новый ответ"
        assert draft_status() == ScaleMapCheckStatus.PASSED
        dialog.reject()
    finally:
        gate.set()
        wait_for(lambda: not page._running)
        window.discard_and_close()


def test_admin_scale_map_marks_mapping_check_stale_after_saved_field_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    secrets = {
        f"shtrih-print-sync:{key}": "test-secret"
        for key in (
            "shop_user",
            "shop_password",
            "warehouse_user",
            "warehouse_password",
            "front",
        )
    }
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: _vault(secrets),
    )
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    write_json(storage.path, _canonical_two_source_config())
    window = OperatorWindow(storage, None)
    window.show()
    try:
        window.nav_buttons[2].click()
        page = window.settings
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        page._record_check("mapping_sample", "shop_mapping", ScaleMapCheckStatus.PASSED)

        def mapping_check():
            return next(
                check
                for check in page.scales._scale_map_checks()["front"]
                if check.title == "Сопоставление полей"
            )

        passed = mapping_check()
        assert passed.status is ScaleMapCheckStatus.PASSED
        assert passed.timestamp
        changed = {
            **section(page.service.mappings["shop_mapping"], "mappings.shop_mapping"),
            "title": "Поля магазина (изменены)",
        }
        page._persist(mappings={**page.service.mappings, "shop_mapping": changed})
        saved = section(
            section(storage.read().get("mappings"), "mappings")["shop_mapping"],
            "mappings.shop_mapping",
        )
        assert saved["title"] == "Поля магазина (изменены)"
        stale = mapping_check()
        assert stale.status is ScaleMapCheckStatus.STALE
        assert stale.state == "Устарело"
        assert stale.timestamp == passed.timestamp
    finally:
        wait_for(lambda: not window.settings_busy)
        window.discard_and_close()


def test_admin_transfer_applies_only_after_credentials_and_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    secrets = {
        "shtrih-print-sync:user": "original-user",
        "shtrih-print-sync:password": "original-password",
        "shtrih-print-sync:front": "1234",
    }
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: SimpleNamespace(
            get_password=lambda service, _user: secrets.get(service),
            set_password=lambda service, _user, value: secrets.__setitem__(
                service, value
            ),
            delete_password=lambda service, _user: secrets.pop(service),
        ),
    )
    storage = LocalSettings(tmp_path / "cashier")
    storage.set_admin_password("test-password")
    config = _diagnostics_settings_data()
    write_json(storage.path, config)
    window = OperatorWindow(storage, None)
    window.show()
    try:
        window.nav_buttons[2].click()
        page = window.settings
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        page.open_section("transfer")
        assert (
            page.transfer._export_button.isVisible()
            and page.transfer._import_button.isVisible()
        )
        exchange_file = tmp_path / "transfer.json"
        monkeypatch.setattr(
            QFileDialog, "getSaveFileName", lambda *_: (str(exchange_file), "")
        )
        monkeypatch.setattr(
            QFileDialog, "getOpenFileName", lambda *_: (str(exchange_file), "")
        )
        page.transfer._export_button.click()
        payload = exchange_file.read_text(encoding="utf-8")
        exported = json.loads(payload)
        assert exported["version"] == 5
        assert "source" not in exported and set(exported["sources"]) == {"default"}
        assert "mappings" in exported
        exported_profile = exported["profiles"]["retail"]
        assert exported_profile["source"] == "default"
        assert exported_profile["mapping"] in exported["mappings"]
        assert exported["mappings"][exported_profile["mapping"]]["source"] == "default"
        assert "original-password" not in payload and "original-user" not in payload
        assert "username_env" not in payload and "password_env" not in payload

        with monkeypatch.context() as dialog:
            dialog.setattr(page, "_secret_dialog", lambda *_: False)
            page.transfer._import_button.click()
        assert storage.read() == config

        def confirm(_title, message, fields, _action, apply) -> bool:
            assert "https://example.com" in message
            assert len(fields) == 3
            with pytest.raises(ValueError, match="от одной до четырёх цифр"):
                apply(["new-user", "new-password", "not digits"])
            assert storage.read() == config and not page.service.pending
            apply(["new-user", "new-password", "30"])
            return True

        monkeypatch.setattr(page, "_secret_dialog", confirm)
        page.transfer._import_button.click()
        raw = storage.read()
        assert "source" not in raw
        raw_sources = section(raw.get("sources"), "sources")
        [(source_id, raw_source_value)] = raw_sources.items()
        raw_source = section(raw_source_value, f"sources.{source_id}")
        raw_profiles = section(raw.get("profiles"), "profiles")
        raw_profile = section(raw_profiles.get("retail"), "profiles.retail")
        assert raw_profile["source"] == source_id
        raw_mappings = section(raw.get("mappings"), "mappings")
        mapping_id = raw_profile["mapping"]
        assert isinstance(mapping_id, str) and mapping_id in raw_mappings
        assert section(raw_mappings[mapping_id], f"mappings.{mapping_id}")[
            "source"
        ] == (source_id)
        settings = parse_settings(raw)
        assert settings.profiles["retail"].mapping_id == mapping_id
        source = settings.sources[source_id]
        assert source.username_env == raw_source["username_env"]
        assert source.password_env == raw_source["password_env"]
        assert storage.get_secret(source.username_env) == "new-user"
        assert storage.get_secret(source.password_env) == "new-password"
        assert storage.get_secret(settings.scales["front"].password_env) == "30"
        assert storage.check_admin_password("test-password")
        assert page._tabs.currentIndex() == page._source_tab
    finally:
        window.discard_and_close()


def test_admin_repairs_disabled_scale_from_old_export(tmp_path, monkeypatch, qt):
    secrets = {}
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: _vault(secrets),
    )
    storage = LocalSettings(tmp_path / "cashier")
    storage.set_admin_password("test-password")
    original = _diagnostics_settings_data()
    write_json(storage.path, original)
    data = json.loads(json.dumps(_canonical_two_source_config()))
    data["scales"]["front"].update(enabled=False, host="bad", profile="missing")
    data["scale_groups"] = {"all": {"name": "Все", "members": ["front"]}}
    path = tmp_path / "old.json"
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(path), ""))
    window = OperatorWindow(storage, None)
    window.show()
    try:
        window.nav_buttons[2].click()
        page = window.settings
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        page.open_section("transfer")
        reviews = []

        def confirm(title, message, fields, action, apply):
            reviews.append(message)
            apply(["user", "password", "user", "password", "1234"])
            return True

        monkeypatch.setattr(page, "_secret_dialog", confirm)
        shop = data["sources"]["shop"]
        shop["url"] = "https://shop.example.com:abc/base"
        write_json(path, {"version": 5, **data})
        page.transfer._import_button.click()
        assert not reviews and not secrets and storage.read() == original
        assert "порт" in page._operation_error.text()
        shop["url"] = "https://shop.example.com/base"
        write_json(path, {"version": 5, **data})
        page.transfer._import_button.click()
        assert "Исправьте перед включением" in reviews[0]
        assert "требуется исправление" in page.scales._scale_list.item(0).text()
        before = storage.read()
        old_secrets = secrets.copy()
        assert "front" in parse_settings(before).disabled_scale_errors
        page.open_section("scales")
        page.scales._open_scale_form("front")
        page.scales._scale_enabled.setCurrentText("Да")
        page.scales._save_scale()
        assert "ассортимент" in page.scales._scale_error.text()
        page.scales._scale_profile.setCurrentIndex(
            page.scales._scale_profile.findData("retail")
        )
        page.scales._scale_password.setText("123")
        for enabled in ("Нет", "Да"):
            page.scales._scale_enabled.setCurrentText(enabled)
            page.scales._save_scale()
            assert "IPv4" in page.scales._scale_error.text()
            assert storage.read() == before and secrets == old_secrets
        page.scales._scale_edits["host"].setText("127.0.0.1")
        page.scales._save_scale()
        settings = parse_settings(storage.read())
        assert set(settings.scales) == {"front"} and not settings.disabled_scale_errors
        assert settings.scale_groups["all"].members == ("front",)
    finally:
        window.discard_and_close()


@pytest.mark.parametrize("version", range(1, 7))
def test_import_recovery_and_reexport(tmp_path, qt, monkeypatch, version):
    data = json.loads(json.dumps(_canonical_two_source_config()))
    for source in data["sources"].values():
        source.pop("username_env")
        source.pop("password_env")
    data["scales"]["front"].pop("password_env")
    data["scales"]["archive"] = dict(
        data["scales"]["front"], name="Архив", enabled=False
    )
    data["scale_groups"] = {"all": {"name": "Зал", "members": ["front", "archive"]}}
    data["profiles"]["retail"]["upload_zero_price"] = True
    fields = data["mappings"]["shop_mapping"]
    fields["name"] = "CustomName"
    if version == 6:
        fields.pop("plu")
        fields.pop("code")
        fields.update(
            product_key="Ref_Key", exchange_rule="11111111-1111-1111-1111-111111111111"
        )
        data["profiles"]["retail"]["multiple_sku"] = "stop"
    if version < 3:
        mappings = data.pop("mappings")
        for profile in data["profiles"].values():
            mapping = mappings[profile.pop("mapping")]
            profile.update({k: v for k, v in mapping.items() if k != "title"})
        if version == 1:
            data["source"] = data.pop("sources")["shop"]
            data["profiles"].pop("stock")
            data["profiles"]["retail"].pop("source")
    else:
        data["profiles"]["shared"] = dict(data["profiles"]["retail"], title="Второй")

    path = tmp_path / "import.json"
    write_json(path, {"version": version, **data})
    expected = read_settings_export(path)
    secrets = {}
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: _vault(secrets),
    )
    storage = LocalSettings(tmp_path / "cashier")
    storage.set_admin_password("test-password")
    storage.save(
        _diagnostics_settings_data(),
        {"user": "login", "password": "old", "front": "30"},
    )
    history = History(tmp_path / "history.sqlite3")
    history.record(
        "check", Outcome("front", "Весы", OutcomeStatus.SUCCESS, "На связи"), "front"
    )
    before = history.recent()
    window = OperatorWindow(storage, history)
    try:
        window.show()
        window.nav_buttons[2].click()
        page = window.settings
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(path), ""))
        reviewed = []

        def confirm(title, message, fields, action, apply):
            reviewed.append(message)
            apply(
                [
                    "42" if label.startswith("Пароль весов") else "PRIVATE"
                    for label, _ in fields
                ]
            )
            return True

        monkeypatch.setattr(page, "_secret_dialog", confirm)
        original = storage.path.read_bytes()
        old_secrets = secrets.copy()
        page.open_section("transfer")
        if version == 6:
            broken = tmp_path / "broken.json"
            broken.write_text("{", encoding="utf-8")
            for name in ("", str(broken)):
                with monkeypatch.context() as patch:
                    patch.setattr(
                        QFileDialog, "getOpenFileName", lambda *_, file=name: (file, "")
                    )
                    page.transfer._import_configuration()
                assert not reviewed and not page.service.pending
                assert storage.path.read_bytes() == original and old_secrets == secrets
                assert history.recent() == before
            replace_file = Path.replace

            def no_space(self, target):
                if target == storage.path:
                    raise OSError(28, "disk full")
                return replace_file(self, target)

            with monkeypatch.context() as patch:
                patch.setattr(Path, "replace", no_space)
                with pytest.raises(OSError, match="disk full"):
                    page.transfer._import_configuration()
            assert storage.path.read_bytes() == original and old_secrets == secrets
            assert not page.service.pending and history.recent() == before
            reviewed.clear()
        for i in range(2):
            previous = credential_refs(storage.read())
            page.open_section("transfer")
            page.transfer._import_configuration()
            assert len(reviewed) == i + 1 and "Зал" in reviewed[-1]
            saved = storage.read()
            refs = credential_refs(saved)
            assert refs.isdisjoint(previous)
            assert set(secrets) == {f"shtrih-print-sync:{key}" for key in refs}
            assert history.recent() == before and not page.service.pending
            backup = tmp_path / "backup.json"
            export_settings(saved, backup)
            assert read_settings_export(backup) == expected
            text = backup.read_text(encoding="utf-8")
            assert json.loads(text)["version"] == (6 if version == 6 else 5)
            assert "PRIVATE" not in text and not any(key in text for key in refs)
    finally:
        window.discard_and_close()


@pytest.mark.parametrize("cleanup_error", [False, True])
def test_admin_multi_source_import_requires_all_credentials_and_cancel_keeps_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt: QApplication,
    cleanup_error: bool,
) -> None:
    secrets = {
        "shtrih-print-sync:user": "old-user",
        "shtrih-print-sync:password": "old-password",
        "shtrih-print-sync:front": "1234",
    }
    original_secrets = dict(secrets)
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: _vault(secrets),
    )
    storage = LocalSettings(tmp_path / "cashier")
    storage.set_admin_password("test-password")
    old_config = _diagnostics_settings_data()
    write_json(storage.path, old_config)

    exported = json.loads(json.dumps(_canonical_two_source_config()))
    for source in exported["sources"].values():
        source.pop("username_env")
        source.pop("password_env")
    for scale in exported["scales"].values():
        scale.pop("password_env")
    export_file = tmp_path / "two-sources.json"
    write_json(export_file, {"version": 3, **exported})

    window = OperatorWindow(storage, None)
    window.show()
    try:
        window.nav_buttons[2].click()
        page = window.settings
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        page.open_section("transfer")
        monkeypatch.setattr(
            QFileDialog, "getOpenFileName", lambda *_: (str(export_file), "")
        )

        seen_fields: list[list[tuple[str, bool]]] = []

        def cancel(_title, _message, fields, _action, _apply) -> bool:
            seen_fields.append(fields)
            return False

        with monkeypatch.context() as dialog:
            dialog.setattr(page, "_secret_dialog", cancel)
            page.transfer._import_button.click()
        assert storage.read() == old_config
        assert secrets == original_secrets and not page.service.pending
        assert len(seen_fields) == 1
        fields = seen_fields[0]
        assert len(fields) == 5
        labels = [caption for caption, _hidden in fields]
        assert any("Магазин" in label for label in labels)
        assert any("Склад" in label for label in labels)
        assert any("front" in label for label in labels)

        def slot(needle: str, hidden: bool) -> int:
            matches = [
                index
                for index, (caption, is_hidden) in enumerate(fields)
                if needle in caption and is_hidden is hidden
            ]
            assert len(matches) == 1, (needle, hidden, labels)
            return matches[0]

        login_shop = slot("Магазин", False)
        password_shop = slot("Магазин", True)
        login_warehouse = slot("Склад", False)
        password_warehouse = slot("Склад", True)
        scale_front = slot("front", True)
        assert (
            len(
                {
                    login_shop,
                    password_shop,
                    login_warehouse,
                    password_warehouse,
                    scale_front,
                }
            )
            == 5
        )
        values = [""] * len(fields)
        values[login_shop] = "shop-user"
        values[password_shop] = "shop-pass"
        values[login_warehouse] = "warehouse-user"
        values[password_warehouse] = "warehouse-pass"
        values[scale_front] = "42"

        def confirm(_title, message, confirm_fields, _action, apply) -> bool:
            assert confirm_fields == fields
            assert "https://shop.example.com/base" in message
            assert "https://warehouse.example.com/base" in message
            missing_password = values.copy()
            missing_password[password_warehouse] = ""
            with pytest.raises(ValueError, match="учётные данные"):
                apply(missing_password)
            assert storage.read() == old_config and not page.service.pending
            assert secrets == original_secrets
            missing_login = values.copy()
            missing_login[login_shop] = ""
            with pytest.raises(ValueError, match="учётные данные"):
                apply(missing_login)
            assert storage.read() == old_config and not page.service.pending
            assert secrets == original_secrets
            bad_scale = values.copy()
            bad_scale[scale_front] = "not digits"
            with pytest.raises(ValueError, match="от одной до четырёх цифр"):
                apply(bad_scale)
            assert storage.read() == old_config and not page.service.pending
            assert secrets == original_secrets
            apply(values)
            return True

        monkeypatch.setattr(page, "_secret_dialog", confirm)
        if cleanup_error:

            def refuse_delete(*args):
                raise RuntimeError("PRIVATE")

            monkeypatch.setattr(storage.vault, "delete_password", refuse_delete)
        page.transfer._import_button.click()
        raw = storage.read()
        assert "source" not in raw
        raw_sources = section(raw.get("sources"), "sources")
        assert set(raw_sources) == {"shop", "warehouse"}
        shop_raw = section(raw_sources.get("shop"), "sources.shop")
        warehouse_raw = section(raw_sources.get("warehouse"), "sources.warehouse")
        assert shop_raw["title"] == "Магазин"
        assert shop_raw["url"] == "https://shop.example.com/base"
        assert shop_raw["timezone"] == "Europe/Moscow"
        assert warehouse_raw["title"] == "Склад"
        assert warehouse_raw["url"] == "https://warehouse.example.com/base"
        assert "timezone" not in warehouse_raw
        shop_user_env = shop_raw.get("username_env")
        shop_password_env = shop_raw.get("password_env")
        warehouse_user_env = warehouse_raw.get("username_env")
        warehouse_password_env = warehouse_raw.get("password_env")
        raw_scales = section(raw.get("scales"), "scales")
        front_raw = section(raw_scales.get("front"), "scales.front")
        front_password_env = front_raw.get("password_env")
        assert isinstance(shop_user_env, str)
        assert isinstance(shop_password_env, str)
        assert isinstance(warehouse_user_env, str)
        assert isinstance(warehouse_password_env, str)
        assert isinstance(front_password_env, str)
        refs = [
            shop_user_env,
            shop_password_env,
            warehouse_user_env,
            warehouse_password_env,
            front_password_env,
        ]
        assert len(set(refs)) == 5
        assert not set(refs) & {
            "settings_export_username",
            "settings_export_password",
            "settings_export_scale_password",
        }
        raw_profiles = section(raw.get("profiles"), "profiles")
        retail_raw = section(raw_profiles.get("retail"), "profiles.retail")
        stock_raw = section(raw_profiles.get("stock"), "profiles.stock")
        assert retail_raw["source"] == "shop"
        assert stock_raw["source"] == "warehouse"
        raw_mappings = section(raw.get("mappings"), "mappings")
        retail_mapping = retail_raw["mapping"]
        stock_mapping = stock_raw["mapping"]
        assert isinstance(retail_mapping, str) and retail_mapping in raw_mappings
        assert isinstance(stock_mapping, str) and stock_mapping in raw_mappings
        assert (
            section(raw_mappings[retail_mapping], f"mappings.{retail_mapping}")[
                "source"
            ]
            == "shop"
        )
        assert (
            section(raw_mappings[stock_mapping], f"mappings.{stock_mapping}")["source"]
            == "warehouse"
        )
        assert storage.get_secret(shop_user_env) == "shop-user"
        assert storage.get_secret(shop_password_env) == "shop-pass"
        assert storage.get_secret(warehouse_user_env) == "warehouse-user"
        assert storage.get_secret(warehouse_password_env) == "warehouse-pass"
        assert storage.get_secret(front_password_env) == "42"
        parsed = parse_settings(raw)
        assert parsed.sources["shop"].title == "Магазин"
        assert parsed.sources["warehouse"].title == "Склад"
        assert parsed.profiles["retail"].source_id == "shop"
        assert parsed.profiles["retail"].mapping_id == retail_mapping
        assert parsed.profiles["stock"].source_id == "warehouse"
        assert parsed.profiles["stock"].mapping_id == stock_mapping
        assert storage.check_admin_password("test-password")
        assert page._tabs.currentIndex() == page._source_tab
        assert page.sources._source_list.count() == 2
        if cleanup_error:
            warning = page._credential_warning.text()
            assert "сохранены" in warning and "удалить" in warning
            assert "PRIVATE" not in warning and "old-password" not in warning
            assert original_secrets.items() <= secrets.items()
        else:
            assert (
                not page._credential_warning.text()
                and not original_secrets.keys() & secrets.keys()
            )
    finally:
        window.discard_and_close()


def test_admin_label_confirmation_is_invalidated_by_scale_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: SimpleNamespace(get_password=lambda *_: "test-secret"),
    )
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    write_json(storage.path, _diagnostics_settings_data())
    window = OperatorWindow(storage, None)
    window.show()
    try:
        window.nav_buttons[2].click()
        page = window.settings
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        page.open_section("scales")
        page._select_key(page.scales._scale_list, "front")
        assert not page.scales._label_check.isEnabled()
        monkeypatch.setattr(
            "shtrih_print_sync.ui.settings.scales.check_scale", lambda *_, **kw: 100
        )
        page.scales._scale_check.click()
        wait_for(lambda: not window.settings_busy)
        assert "Весы: Проверено" in page._setup_route.text()
        assert page.scales._label_check.isEnabled()
        assert page.scales._label_check.text() == "Подтвердить этикетку…"
        monkeypatch.setattr(
            "shtrih_print_sync.ui.settings.scales.question", lambda *args: True
        )
        page.scales._label_check.click()
        assert "Контрольная этикетка: Проверено" in page._setup_route.text()

        page.scales._open_scale_form("front")
        page.scales._scale_edits["port"].setText("1112")
        page.scales._save_scale()
        assert "Весы: Сохранено" in page._setup_route.text()
        assert "Контрольная этикетка: Не проверено" in page._setup_route.text()
        assert not page.scales._label_check.isEnabled()
    finally:
        window.discard_and_close()


def test_admin_recovery_requires_login_with_new_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    code = storage.issue_admin_recovery_code("test-password")
    config = _diagnostics_settings_data()
    write_json(storage.path, config)
    window = OperatorWindow(storage, None)
    window.show()
    try:
        window.nav_buttons[2].click()
        page = window.settings
        assert page.auth._recovery_button.isVisible()

        def confirm(_title, _message, fields, _action, apply) -> bool:
            assert all(hidden for _, hidden in fields)
            apply([code, "new-password", "new-password"])
            return True

        monkeypatch.setattr(page.auth, "_secret_dialog", confirm)
        page.auth._recovery_button.click()
        assert page._auth_panel.isVisible() and not page._editor.isVisible()
        assert storage.read() == config
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        assert page._auth_panel.isVisible()
        page.auth._auth_password.setText("new-password")
        page.auth._auth_button.click()
        assert page._editor.isVisible()
    finally:
        window.discard_and_close()


def _diagnostics_settings_data() -> dict[str, object]:
    return {
        "sources": {
            "default": {
                "url": "https://example.com/a/sbm/demo",
                "username_env": "user",
                "password_env": "password",
            },
        },
        "mappings": {
            "retail_mapping": {
                "source": "default",
                "entity": "Catalog_Goods",
                "plu": "PLU",
                "code": "Code",
                "name": "Description",
                "price": "Price",
            },
        },
        "profiles": {
            "retail": {
                "source": "default",
                "mapping": "retail_mapping",
                "filter": "IsWeighted eq true",
            },
        },
        "scales": {
            "front": {
                "name": "front",
                "host": "127.0.0.1",
                "port": 1111,
                "profile": "retail",
                "password_env": "front",
            },
        },
    }


def _stop_settings_data() -> dict[str, object]:
    config = _diagnostics_settings_data()
    scales = config["scales"]
    assert isinstance(scales, dict)
    for port, key in [(1112, "back"), (1113, "spare")]:
        scales[key] = {**scales["front"], "port": port, "name": key}
    return config


def test_partial_write_is_an_error_in_details_and_journal(tmp_path, qt):
    storage = LocalSettings(tmp_path)
    write_json(storage.path, _diagnostics_settings_data())
    history = History(tmp_path / "writes.sqlite3")
    page = ExchangePage(storage, history)
    try:
        page.action = "sync"
        summary = upload_summary(
            UploadResult(0, 0, partial=1, accepted_lines=1, total_lines=2)
        )
        message = f"Выгрузка не завершена.\n{summary}"
        page.session.begin(["front"])
        page.session.complete({"p": CatalogResult([], [])}, {"front": "p"}, {})
        assert page.session.start_upload(["front"])
        page.show_outcome(Outcome("front", "front", OutcomeStatus.ERROR, message))
        assert page.details_text["front"] == message
        assert page.session.retry_keys == ["front"]
        assert not history.last_successes()
        assert history.recent()[0][-1] == message
    finally:
        page.close()
        page.deleteLater()


def test_error_opens_exact_journal_run_without_losing_filters(tmp_path, qt):
    storage = LocalSettings(tmp_path)
    write_json(storage.path, _diagnostics_settings_data())
    history = History(tmp_path / "writes.sqlite3")
    window = OperatorWindow(storage, history)
    window.resize(660, 360)
    window.show()
    try:
        page = window.exchange
        page.session.begin(["front"])
        page.session.complete({"p": CatalogResult([], [])}, {"front": "p"}, {})
        assert page.session.start_upload(["front"])
        page.show_outcome(Outcome("front", "Весы", OutcomeStatus.ERROR, "Ошибка А"))
        history.record(
            "sync",
            Outcome("front", "Весы", OutcomeStatus.ERROR, "Ошибка Б"),
            "front",
            run_id="other",
        )
        journal = window.journal
        journal.search.setText("Ошибка Б")
        page.scales.selectRow(page.rows["front"])
        page.summary_button.click()
        assert page.reports.journal.isVisible()
        page.reports.journal.click()
        assert window.pages.currentWidget() is journal
        assert "Ошибка А" in journal.details.toPlainText()
        assert "Ошибка Б" not in journal.details.toPlainText()
        assert journal.restore_filters.isVisible()
        journal.restore_filters.click()
        assert journal.search.text() == "Ошибка Б"
        assert "Ошибка Б" in journal.details.toPlainText()
        journal.search.clear()
        history.record(
            "sync",
            Outcome("front", "Весы", OutcomeStatus.SUCCESS, "Повтор"),
            "front",
            run_id="other",
            attempt=1,
        )
        history.record(
            "check",
            Outcome("front", "Весы", OutcomeStatus.SUCCESS, "На связи"),
            "front",
            run_id="newer",
        )
        journal.reload()
        assert "Повтор" in journal.details.toPlainText()
        journal.open_run("run:removed")
        assert not journal.copy_report.isEnabled() and journal.entries.rowCount() == 0
        assert page.session.retry_keys == ["front"] and page.job is None
    finally:
        window.discard_and_close()


def test_stop_upload_button_is_visible_only_during_sync_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    storage = LocalSettings(tmp_path)
    write_json(storage.path, _stop_settings_data())
    page = ExchangePage(storage, None)
    prepare_started = Event()
    prepare_release = Event()
    write_started = Event()
    write_release = Event()
    check_started = Event()
    check_release = Event()
    catalog = CatalogResult([Product(4, 1234, "Яблоки", 12990)], [])

    async def prepare(settings, keys, get_secret, *, trace):
        assert keys == ["front", "back", "spare"]
        prepare_started.set()
        try:
            assert prepare_release.wait(timeout=10)
        finally:
            prepare_release.set()
        return {"retail": catalog}

    def exchange(
        settings: Settings,
        keys: list[str],
        action: Action,
        get_secret: SecretReader,
        on_progress: Callable[[str], None],
        on_result: Callable[[Outcome], None],
        *,
        stop_requested: Callable[[], bool] | None = None,
        **kwargs,
    ) -> None:
        if action == "check":
            check_started.set()
            try:
                assert check_release.wait(timeout=10)
            finally:
                check_release.set()
            for key in keys:
                on_result(
                    Outcome(
                        key,
                        settings.scales[key].name,
                        OutcomeStatus.SUCCESS,
                        "На связи.",
                    )
                )
            return
        assert callable(stop_requested)
        write_started.set()
        try:
            assert write_release.wait(timeout=10)
        finally:
            write_release.set()
        for key in keys:
            on_result(
                Outcome(
                    key, settings.scales[key].name, OutcomeStatus.SUCCESS, "Записано."
                )
            )

    monkeypatch.setattr("shtrih_print_sync.ui.exchange.prepare_upload", prepare)
    monkeypatch.setattr("shtrih_print_sync.ui.exchange.run_scales", exchange)
    page.show()
    try:
        button = page.stop_upload_button
        assert not button.isVisible()
        page.select_all()
        page.upload_button.click()
        wait_for(lambda: prepare_started.is_set())
        assert not button.isVisible()

        prepare_release.set()
        wait_for(lambda: write_started.is_set())
        assert button.isVisible()
        assert button.isEnabled()
        assert button.text() == "Остановить после текущих весов"

        write_release.set()
        wait_for(lambda: page.job is None)
        assert not button.isVisible()

        page.check_button.click()
        wait_for(lambda: check_started.is_set())
        assert not button.isVisible()
        check_release.set()
        wait_for(lambda: page.job is None)
        assert not button.isVisible()
    finally:
        prepare_release.set()
        write_release.set()
        check_release.set()
        page.executor.shutdown(wait=True)
        page.hide()


def test_stop_after_current_weights_marks_remaining_unprocessed_and_resumes_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    storage = LocalSettings(tmp_path)
    write_json(storage.path, _stop_settings_data())
    page = ExchangePage(storage, None)
    preparations: list[list[str]] = []
    runs: list[list[str]] = []
    write_started = Event()
    stop_seen = Event()
    write_release = Event()
    catalog = CatalogResult([Product(4, 1234, "Яблоки", 12990)], [])

    async def prepare(settings, keys, get_secret, *, trace):
        preparations.append(keys.copy())
        return {"retail": catalog}

    def exchange(
        settings: Settings,
        keys: list[str],
        action: Action,
        get_secret: SecretReader,
        on_progress: Callable[[str], None],
        on_result: Callable[[Outcome], None],
        *,
        stop_requested: Callable[[], bool] | None = None,
        **kwargs,
    ) -> None:
        assert action == "sync"
        assert callable(stop_requested)
        runs.append(keys.copy())
        if len(runs) > 1:
            assert not stop_requested()
            for key in keys:
                on_result(
                    Outcome(
                        key,
                        settings.scales[key].name,
                        OutcomeStatus.SUCCESS,
                        "Записано.",
                    )
                )
            return
        write_started.set()
        try:
            on_result(
                Outcome(
                    keys[0],
                    settings.scales[keys[0]].name,
                    OutcomeStatus.SUCCESS,
                    "Записано.",
                )
            )
            deadline = time.monotonic() + 10
            while not stop_requested():
                assert not write_release.is_set(), "Тест завершился до остановки."
                assert time.monotonic() < deadline, "Остановка не запрошена вовремя."
                time.sleep(0.01)
            stop_seen.set()
            assert write_release.wait(timeout=10)
            for key in keys[1:]:
                on_result(
                    Outcome(
                        key,
                        settings.scales[key].name,
                        OutcomeStatus.UNPROCESSED,
                        f"Не обработано: остановлено до записи ({key}).",
                    )
                )
        finally:
            write_release.set()

    monkeypatch.setattr("shtrih_print_sync.ui.exchange.prepare_upload", prepare)
    monkeypatch.setattr("shtrih_print_sync.ui.exchange.run_scales", exchange)
    page.show()
    try:
        page.select_all()
        page.upload_button.click()
        wait_for(lambda: write_started.is_set())
        button = page.stop_upload_button
        assert button.isVisible()
        assert button.isEnabled()

        button.click()
        assert not button.isEnabled()
        wait_for(lambda: stop_seen.is_set())
        assert button.isVisible()
        write_release.set()
        wait_for(lambda: page.job is None)

        assert not button.isVisible()
        for key, expected in (
            ("front", "Записано."),
            ("back", "Не обработано"),
            ("spare", "Не обработано"),
        ):
            item = page.scales.item(page.rows[key], 3)
            assert item is not None and item.text() == expected
        summary = "\n".join(
            part
            for part in (
                page.status.text(),
                page.write_summary,
                page.summary_label.text(),
            )
            if part
        )
        assert "останов" in summary.lower()
        assert "не обработано" in summary.lower()
        assert "2" in summary
        assert page.session.retry_keys == []
        assert not page.retry_button.isVisible()

        assert preparations == [["front", "back", "spare"]]
        page.upload_button.click()
        wait_for(lambda: len(runs) == 2 and page.job is None)
        assert preparations == [["front", "back", "spare"], ["front", "back", "spare"]]
        assert runs[1] == ["front", "back", "spare"]
        assert (
            page.status.text() == "Выгрузка: полностью — 3, частично — 0, ошибок — 0."
        )
        assert page.session.retry_keys == []
        assert not page.retry_button.isVisible()
    finally:
        write_release.set()
        page.executor.shutdown(wait=True)
        page.hide()


@pytest.mark.parametrize("close", [False, True])
def test_background_report_keeps_original_run(tmp_path, qt, monkeypatch, close):
    history = History(tmp_path / "journal.sqlite3")
    history.record(
        "check", Outcome("a", "Первый", OutcomeStatus.SUCCESS, "Другой"), "a"
    )
    history.record(
        "check", Outcome("b", "Второй", OutcomeStatus.SUCCESS, "Выбран", "trace:b"), "b"
    )
    window = OperatorWindow(LocalSettings(tmp_path), history)
    journal = window.journal
    journal.reload()
    entered, release, finished = Event(), Event(), Event()
    calls = []

    def resolve(directory, references):
        calls.append(references)
        entered.set()
        release.wait(2)
        finished.set()
        return {"trace:b": "Подробный отчёт"}

    monkeypatch.setattr("shtrih_print_sync.ui.journal.resolve_reports", resolve)
    qt.clipboard().setText("до")
    try:
        journal.copy_report.click()
        wait_for(entered.is_set)
        assert not finished.is_set()
        journal.search.setText("Первый")
        journal.copy_diagnostics()
        assert not journal.copy_report.isEnabled()
        assert "Другой" in journal.details.toPlainText()
        if close:
            window.discard_and_close()
        release.set()
        wait_for(finished.is_set)
        if close:
            QTest.qWait(120)
            assert qt.clipboard().text() == "до"
        else:
            wait_for(journal.copy_report.isEnabled)
            text = qt.clipboard().text()
            assert (
                "Выбран" in text and "Подробный отчёт" in text and "Другой" not in text
            )
        assert calls == [["trace:b"]]
    finally:
        release.set()
        window.discard_and_close()


@pytest.mark.parametrize("choice", ["save", "cancel", "error", "exact"])
def test_report_limit_in_utf8_bytes(tmp_path, qt, monkeypatch, choice):
    history = History(tmp_path / "journal.sqlite3")
    history.record(
        "check",
        Outcome("key", "Весы", OutcomeStatus.SUCCESS, "Итог", "Сведения"),
        "key",
    )
    journal = JournalPage(history)
    journal.reload()
    journal.copy_report.click()
    wait_for(journal.copy_report.isEnabled)
    expected = qt.clipboard().text().encode()
    assert "Сведения".encode() in expected
    qt.clipboard().setText("до")
    limit = len(expected) if choice == "exact" else len(expected) - 1
    monkeypatch.setattr("shtrih_print_sync.ui.journal.CLIPBOARD_LIMIT", limit)
    target = tmp_path / "report.txt"
    dialogs = []

    def choose(*args):
        dialogs.append(args)
        return (
            ""
            if choice == "cancel"
            else str(tmp_path if choice == "error" else target),
            "",
        )

    monkeypatch.setattr(QFileDialog, "getSaveFileName", choose)
    journal.copy_report.click()
    wait_for(journal.copy_report.isEnabled)
    assert len(dialogs) == (0 if choice == "exact" else 1)
    assert qt.clipboard().text() == (expected.decode() if choice == "exact" else "до")
    if choice == "save":
        assert target.read_bytes() == expected
    else:
        assert not target.exists()
    if choice == "error":
        assert "Не удалось" in journal.report_status.text()
    journal.close()


def test_report_failure_preserves_summary_and_hides_exception(
    tmp_path, qt, monkeypatch
):
    history = History(tmp_path / "journal.sqlite3")
    history.record(
        "sync",
        Outcome("key", "Весы", OutcomeStatus.SUCCESS, "Готово", "trace:test"),
        "key",
    )
    journal = JournalPage(history)
    journal.reload()

    def failed(*args):
        raise OSError("PRIVATE")

    monkeypatch.setattr("shtrih_print_sync.ui.journal.resolve_reports", failed)
    journal.copy_report.click()
    wait_for(journal.copy_report.isEnabled)
    text = qt.clipboard().text()
    assert "Готово" in text and "Не удалось прочитать" in text
    assert "PRIVATE" not in text
    journal.close()


def test_journal_copies_resolved_trace_and_result(
    tmp_path: Path, qt: QApplication
) -> None:
    with Trace("Проверка", tmp_path) as trace:
        trace.note("Метка отчёта")
    stored = trace.reference
    assert stored.startswith("trace:")

    history = History(tmp_path / "journal.sqlite3")
    history.record(
        "check", Outcome("key", "Весы", OutcomeStatus.SUCCESS, "Итог", stored), "key"
    )
    journal = JournalPage(history)
    journal.reload()

    text = journal.details.toPlainText()
    assert "Итог" in text
    assert stored not in text
    assert journal.copy_report.isEnabled()
    journal.copy_report.click()
    wait_for(journal.copy_report.isEnabled)
    copied = qt.clipboard().text()
    assert "Метка отчёта" in copied
    assert stored not in copied


def test_journal_keeps_legacy_plain_report(tmp_path: Path, qt: QApplication) -> None:
    stored = "Старый отчёт без ссылки"
    history = History(tmp_path / "journal.sqlite3")
    history.record(
        "check", Outcome("key", "Весы", OutcomeStatus.SUCCESS, "Итог", stored), "key"
    )
    journal = JournalPage(history)
    journal.reload()

    assert "Итог" in journal.details.toPlainText()
    assert journal.copy_report.isEnabled()
    assert "Перед отправкой" in journal.report_hint.text()
    assert "адреса" in journal.report_hint.text()
    journal.copy_report.click()
    wait_for(journal.copy_report.isEnabled)
    copied = qt.clipboard().text()
    assert stored in copied and "Итог" in copied


def test_journal_explains_lost_trace_after_rotation(
    tmp_path: Path, qt: QApplication
) -> None:
    with Trace("Старая проверка", tmp_path) as old:
        old.note("Старая метка")
    stored = old.reference

    # Ротация удаляет старые сегменты журнала вместе со ссылкой на операцию.
    for segment in (tmp_path / "diagnostics").glob("events-*.jsonl"):
        segment.unlink()

    history = History(tmp_path / "journal.sqlite3")
    history.record(
        "check", Outcome("key", "Весы", OutcomeStatus.SUCCESS, "Итог", stored), "key"
    )
    journal = JournalPage(history)
    journal.reload()

    text = journal.details.toPlainText()
    assert "Старая метка" not in text
    assert stored not in text
    assert "Диагностика" in text
    assert journal.copy_report.isEnabled()
    journal.copy_report.click()
    wait_for(journal.copy_report.isEnabled)
    copied = qt.clipboard().text()
    assert "Итог" in copied and "недоступен" in copied and stored not in copied


def test_bad_dates_do_not_hide_history_or_replace_last_success(tmp_path, qt):
    storage = LocalSettings(tmp_path)
    data = _diagnostics_settings_data()
    write_json(storage.path, data)
    target = journal_target("front", parse_settings(data).scales["front"])
    history = History(tmp_path / "journal.sqlite3")
    valid = "2026-01-02T10:00:00+00:00"
    rows = [
        (valid, 1, "Сверено", None),
        ("", 1, "Без даты", None),
        ("broken", 1, "Битая дата", "new"),
        ("bad", 98, "Другой статус", "other"),
    ]
    with closing(sqlite3.connect(history.path)) as db, db:
        db.executemany(
            "INSERT INTO results (completed_at,ok,message,run_id,target,name,action) VALUES (?,?,?,?,?,'Весы','sync')",
            [(*row, target) for row in rows],
        )
    window = OperatorWindow(storage, history)
    try:
        assert history.last_successes() == {target: valid}
        last = window.exchange.scales.item(0, 4)
        assert last is not None and last.toolTip() == local_time(valid)
        journal = window.journal
        journal.reload()
        assert journal.entries.rowCount() == 4
        for needle in ("Без даты", "Битая дата", "Другой статус"):
            journal.search.setText(needle)
            assert journal.entries.rowCount() == 1
            item = journal.entries.item(0, 0)
            assert item is not None and "Дата неизвестна" in item.text()
            journal.copy_report.click()
            wait_for(journal.copy_report.isEnabled)
            text = qt.clipboard().text()
            assert "Дата неизвестна" in text and needle in text
        assert "Неизвестно (98)" in journal.details.toPlainText()
        journal.search.setText("Сверено")
        assert local_time(valid) in journal.details.toPlainText()
        with closing(sqlite3.connect(history.path)) as db:
            assert (
                db.execute(
                    "SELECT completed_at,ok,message,run_id FROM results ORDER BY id"
                ).fetchall()
                == rows
            )
    finally:
        window.discard_and_close()


def test_journal_search_and_filters_include_preparation_failures(
    tmp_path: Path, qt: QApplication
) -> None:
    history = History(tmp_path / "journal.sqlite3")
    history.record(
        "prepare",
        Outcome("front", "Прилавок", OutcomeStatus.SUCCESS, "Товары получены"),
        "front",
        run_id="upload",
    )
    history.record(
        "prepare",
        Outcome("back", "Склад", OutcomeStatus.ERROR, "Нет цен для СКЛАДА"),
        "back",
        run_id="upload",
    )
    history.record(
        "sync",
        Outcome("front", "Прилавок", OutcomeStatus.SUCCESS, "Записано"),
        "front",
        run_id="upload",
    )
    history.record(
        "check",
        Outcome("back", "Склад", OutcomeStatus.SUCCESS, "На связи"),
        "back",
        run_id="check",
    )
    journal = JournalPage(history)
    journal.reload()
    assert journal.entries.rowCount() == 2
    journal.entries.selectRow(1)
    selected = journal._selected_run
    journal.reload()
    assert journal._selected_run == selected and journal.entries.currentRow() == 1
    journal.search.setText("нет цен для склада")
    assert journal.entries.rowCount() == 1
    assert "Записано" in journal.details.toPlainText()
    journal.status_filter.setCurrentIndex(journal.status_filter.findData("error"))
    assert journal.entries.rowCount() == 1
    journal.operation_filter.setCurrentIndex(journal.operation_filter.findData("check"))
    assert journal.entries.rowCount() == 0
    assert not journal.copy_report.isEnabled()
    journal.operation_filter.setCurrentIndex(journal.operation_filter.findData("sync"))
    assert journal.entries.rowCount() == 1
    assert journal.copy_report.isEnabled()
    journal.copy_report.click()
    wait_for(journal.copy_report.isEnabled)
    report = qt.clipboard().text()
    assert "Прилавок" in report and "Записано" in report
    assert "Склад" in report and "Нет цен для СКЛАДА" in report


@pytest.fixture
def mixed_catalog():
    return CatalogResult(
        [
            Product(1, 101, "Сыр", 0),
            Product(2, 102, "Сок", 0),
            Product(3, 103, "Чай", 12500),
        ],
        ["Без цены"],
        excluded=("Хлеб",),
        inactive_exclusions=2,
        issues=(
            CatalogIssue(
                "price_zero_substitution",
                "Цена",
                "Цена отсутствует",
                "Сок",
                action="warning",
            ),
            CatalogIssue(
                "name_shortened",
                "Название",
                "На этикетке: Чай",
                "Чай весовой",
                action="warning",
            ),
            CatalogIssue(
                "shelf_life_months_converted",
                "Срок",
                "2 мес. → 60 дн.",
                "Чай",
                action="warning",
            ),
            CatalogIssue(
                "price_skipped", "Цена", "Нет цены за кг", "Груши", action="skip"
            ),
        ),
    )


@pytest.mark.parametrize("offline", [False, True])
def test_same_catalog_notices_in_preview_plan_exchange_and_journal(
    tmp_path, monkeypatch, qt, capsys, mixed_catalog, offline
):
    storage = LocalSettings(tmp_path)
    write_json(storage.path, _diagnostics_settings_data())
    settings = parse_settings(storage.read())
    history = History(tmp_path / "notices.sqlite3")
    page = ExchangePage(storage, history)
    preview = CatalogPreview()
    catalog = mixed_catalog
    prepared = {"retail": catalog}
    checks = [
        "Явная нулевая цена из 1С: 1",
        "Подстановка нуля: 1",
        "Сокращённые названия: 1",
        "Пересчитан срок годности: 1",
        "Исключено вручную: 1",
        "Исключений вне текущего отбора: 2",
        "Цена отсутствует",
        "На этикетке: Чай",
        "2 мес. → 60 дн.",
        "Нет цены за кг",
        "Хлеб",
    ]

    def check(text):
        for expected in checks:
            assert expected in text
        assert "https://" not in text and "secret" not in text

    async def prepare(*args, **kwargs):
        return prepared

    async def read(*args):
        return catalog

    def secret(_):
        if offline:
            raise ValueError("Нет связи")
        return "secret"

    monkeypatch.setattr(cli, "load_settings", lambda _: settings)
    monkeypatch.setattr(cli, "secret", secret)
    monkeypatch.setattr(cli, "preview_catalog", read)
    monkeypatch.setattr(jobs, "operation_lock", lambda _: nullcontext())
    monkeypatch.setattr(jobs, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(jobs, "prepare_upload", prepare)
    monkeypatch.setattr(
        jobs, "upload_scale", lambda *args, **kwargs: UploadResult(3, 0)
    )
    monkeypatch.setattr(
        jobs,
        "plan_scale",
        lambda *args, **kwargs: tuple(
            WritePlanEntry(p, "unchanged") for p in catalog.products
        ),
    )
    try:
        preview.show_catalog(catalog)
        check(
            "\n".join(
                [
                    preview.summary.text(),
                    *(
                        preview.skipped.item(i).text()
                        for i in range(preview.skipped.count())
                    ),
                    preview.excluded.item(0).text(),
                ]
            )
        )
        assert preview.skipped.count() == 4
        page.session.begin(["front"])
        assert not page.finish_prepare(prepared, "")
        page.update_buttons()
        check(page.write_summary)
        check(history.recent()[0][-1])
        (plan,) = jobs.plan_scales(settings, ["front"], cli.secret)
        assert plan.ok is not offline
        check(format_write_plan(plan))
        page.action = "sync"
        jobs.run_scales(
            settings,
            ["front"],
            "sync",
            cli.secret,
            lambda _: None,
            page.show_outcome,
            prepared=prepared,
        )
        check(page.details_text["front"])
        check(history.recent()[0][-1])
        for command, target in [
            ("preview", "retail"),
            ("plan", "front"),
            ("sync", "front"),
        ]:
            monkeypatch.setattr(
                sys, "argv", ["shtrih-print-sync", "--strict", command, target]
            )
            assert cli.main() == (1 if offline and command != "preview" else 3)
            output = capsys.readouterr()
            check(output.out + output.err)
            assert output.err.count("На этикетке: Чай") == 1
            assert "На этикетке: Чай" not in output.out
    finally:
        page.close()
        page.deleteLater()
        preview.deleteLater()


def test_warnings_do_not_require_confirmation(tmp_path, qt, mixed_catalog):
    storage = LocalSettings(tmp_path)
    write_json(storage.path, _diagnostics_settings_data())
    page = ExchangePage(storage, None)
    try:
        page.session.begin(["front"])
        catalog = replace(
            mixed_catalog,
            skipped=[],
            issues=tuple(
                issue for issue in mixed_catalog.issues if issue.action == "warning"
            ),
        )
        assert page.finish_prepare({"retail": catalog}, "")
        assert "Подстановка нуля: 1" in page.details_text["front"]
        assert "Предупреждений: 3" in page.details_text["front"]
    finally:
        page.close()
        page.deleteLater()


@pytest.mark.parametrize("with_exclusions", [False, True])
def test_prepare_records_trace_reference_not_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt: QApplication,
    with_exclusions: bool,
) -> None:
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: SimpleNamespace(get_password=lambda *_: "test-secret"),
    )
    storage = LocalSettings(tmp_path)
    write_json(storage.path, _diagnostics_settings_data())
    settings = parse_settings(storage.read())
    history = History(tmp_path / "prepare.sqlite3")
    prepared = {
        "retail": CatalogResult(
            [Product(4, 1234, "Яблоки", 12990)],
            [],
            excluded=("Груши",) if with_exclusions else (),
            inactive_exclusions=1 if with_exclusions else 0,
        )
    }

    async def prepare(settings, keys, get_secret, *, trace):
        trace.note("Подготовка проверена")
        return prepared

    monkeypatch.setattr("shtrih_print_sync.ui.exchange.prepare_upload", prepare)
    page = ExchangePage(storage, history)
    try:
        result, reference = page._prepare(settings, ["front"], storage.get_secret)
        assert result == prepared
        assert reference.startswith("trace:")
        assert "Подготовка проверена" in resolve_report(storage.path.parent, reference)

        page.settings = settings
        page.session.begin(["front"])
        assert page.finish_prepare(result, reference)

        row = history.recent_detailed()[0]
        assert row[2] == "prepare"
        assert row[4].startswith("Ассортимент: retail.\nПодготовлено товаров: 1.")
        if with_exclusions:
            assert "Исключено вручную: 1" in row[4] and "Груши" in row[4]
            assert "Исключений вне текущего отбора: 1" in row[4]
            assert "пропущено" not in row[4].casefold()
        assert "Диагностика" not in row[4]
        assert row[-1] == reference
    finally:
        page.executor.shutdown(wait=True)


def test_diagnostics_settings_persist_from_gui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: SimpleNamespace(get_password=lambda *_: "test-secret"),
    )
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    window = OperatorWindow(storage, History(tmp_path / "diagnostics.sqlite3"))
    page = window.settings
    try:
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        page.open_section("diagnostics")
        assert page._tabs.currentIndex() == page._maintenance_tab
        assert page._maintenance_tabs.currentIndex() == page._diagnostics_tab
        assert load_log_settings(tmp_path) == LogSettings()

        page.maintenance._log_level.setCurrentIndex(
            page.maintenance._log_level.findData("DEBUG")
        )
        page.maintenance._log_limit.setValue(200)
        assert page.dirty
        page.maintenance._diagnostics_save.click()

        assert load_log_settings(tmp_path) == LogSettings(level="DEBUG", max_mib=200)
        assert not page.dirty

        page.maintenance._load_diagnostics()
        assert page.maintenance._log_level.currentData() == "DEBUG"
        assert page.maintenance._log_limit.value() == 200
    finally:
        window.discard_and_close()


def test_navigation_and_close_wait_for_settings_operation(tmp_path, qt):
    window = OperatorWindow(LocalSettings(tmp_path), None)
    window.show()
    try:
        window.activateWindow()
        wait_for(window.isActiveWindow)
        window.navigate(2)
        window.settings_busy_changed(True)
        window.navigate(1)
        assert window.pages.currentWidget() is window.settings
        assert not window.close()
        assert window.close_notice.isVisible()
        assert not window.updates._updates_closed
        window.settings_busy_changed(False)
        window.navigate(1)
        assert window.pages.currentWidget() is window.journal
        assert window.journal.search.hasFocus()
    finally:
        window.settings_busy_changed(False)
        window.discard_and_close()
    assert window.updates._updates_closed
    assert not window.updates._background_update_timer.isActive()


def test_offline_licenses(tmp_path, monkeypatch, qt):
    from shtrih_print_sync.ui import help_page

    path = tmp_path / "THIRD-PARTY.txt"
    content = "Qt — LGPL v3\n<copyright> & другие уведомления"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(help_page, "NOTICES", path)
    page = help_page.HelpPage("test")
    page.show()
    try:
        button = next(b for b in page.findChildren(QPushButton) if "LGPL" in b.text())
        button.click()
        assert page.reports.text.window() is page and page.reports.text.isReadOnly()
        assert page.reports.text.toPlainText() == content
        page.reports.back.click()
        assert page.scroll_area.isVisible()
        path.unlink()
        button.click()
        assert page.reports.text.toPlainText() == "Не удалось прочитать файл лицензий."
    finally:
        page.deleteLater()


def test_operator_view_resizes_without_losing_checked_scale(tmp_path, qt):
    storage = LocalSettings(tmp_path)
    write_json(storage.path, _canonical_two_source_config())
    window = OperatorWindow(storage, History(tmp_path / "history.sqlite3"))
    window.show()
    try:
        page = window.exchange
        page.scales.selectRow(0)
        for width, height in ((1080, 680), (660, 360), (660, 440), (1366, 768)):
            window.resize(width, height)
            qt.processEvents()
            assert window.width() <= width + 1 and window.height() <= height + 1
            assert page.scales.viewport().height() >= page.scales.rowHeight(0)
            assert page.selected_keys() == ["front"] and page.job is None
            assert_visible_button(page.upload_button)
            assert_visible_button(page.check_button)
    finally:
        window.discard_and_close()


def test_offline_help_keyboard_navigation_and_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    monkeypatch.setattr(
        "shtrih_print_sync.ui.window.installed_version", lambda: "0.2.8"
    )
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    config = _diagnostics_settings_data()
    name = "Весы самообслуживания овощного отдела № 12"
    title = "Розничный ассортимент большого торгового зала"
    scales = config["scales"]
    profiles = config["profiles"]
    assert isinstance(scales, dict) and isinstance(profiles, dict)
    scales["front"]["name"] = name
    profiles["retail"]["title"] = title
    scales["back"] = {**scales["front"], "port": 1112, "name": "back"}
    write_json(storage.path, config)
    window = OperatorWindow(storage, None)
    window.resize(660, 360)
    window.show()
    try:
        window.activateWindow()
        wait_for(lambda: window.isActiveWindow() and qt.activeWindow() is window)
        QTest.keyClick(window, Qt.Key.Key_F1)
        assert window.pages.currentWidget() is window.help_page
        assert window.help_page.version_label.text() == "Установленная версия: 0.2.8"
        assert window.help_page.scroll_area.hasFocus()
        help_page = window.help_page
        help_page.search.setText("сверка ПЛУ")
        assert help_page.sections["automation"].isVisible()
        assert not help_page.sections["upload"].isVisible()
        help_page.search.setText("zzzz")
        assert help_page.no_results.isVisible()
        help_page.search.clear()
        assert help_page.sections["upload"].isVisible()
        assert not window.settings.auth._unlocked
        assert window.updates._update_job is None

        QTest.keyClick(window, Qt.Key.Key_2, Qt.KeyboardModifier.ControlModifier)
        assert window.pages.currentWidget() is window.journal
        assert window.journal.search.hasFocus()
        QTest.keyClick(window, Qt.Key.Key_1, Qt.KeyboardModifier.ControlModifier)
        assert window.pages.currentWidget() is window.exchange
        assert window.exchange.scales.hasFocus()
        QTest.keyClick(window.exchange.scales, Qt.Key.Key_Tab)
        focus = qt.focusWidget()
        assert focus is not None
        QTest.keyClick(focus, Qt.Key.Key_Backtab)
        assert window.exchange.scales.hasFocus()
        for column, text in [(1, name), (2, title)]:
            cell = window.exchange.scales.item(0, column)
            assert cell is not None and cell.toolTip() == text
        assert_visible_button(window.exchange.upload_button)
        assert_visible_button(window.exchange.check_button)
        assert window.exchange.selected_keys() == []
        QTest.keyClick(window.exchange.scales, Qt.Key.Key_Space)
        assert window.exchange.selected_keys() == ["front"]
        assert window.exchange.upload_button.isEnabled() and window.exchange.job is None
    finally:
        window.discard_and_close()


def test_action_row_reflows_when_resized_and_when_action_changes(qt):
    row = ActionRow()
    primary = QPushButton("Проверить ассортимент")
    secondary = QPushButton("Назад")
    row.controls.addWidget(primary)
    row.controls.addWidget(secondary)
    # У родителя фиксированная ширина, как у страницы в узком окне.
    row.setFixedWidth(360)
    primary.setMinimumWidth(280)
    secondary.setMinimumWidth(100)
    row.show()
    try:
        qt.processEvents()
        assert secondary.y() >= primary.y() + primary.height()
        row.setFixedWidth(480)
        qt.processEvents()
        assert secondary.x() >= primary.x() + primary.width()
        primary.setMinimumWidth(400)
        row.reflow()
        qt.processEvents()
        assert secondary.y() >= primary.y() + primary.height()
    finally:
        row.close()


def assert_visible_button(button):
    QApplication.processEvents()
    QTest.qWait(20)
    assert button.isVisible()
    assert button.visibleRegion().boundingRect() == button.rect(), button.text()
    assert button.width() >= button.minimumSizeHint().width(), button.text()


def test_keyboard_recovery_error_and_cancel(tmp_path, qt):
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    storage.issue_admin_recovery_code("test-password")
    window = OperatorWindow(storage, None)
    window.resize(660, 360)
    window.show()
    try:
        window.activateWindow()
        wait_for(window.isActiveWindow)
        window.navigate(2)
        auth = window.settings.auth
        assert_visible_button(auth._recovery_button)
        assert auth._auth_password.hasFocus()
        result = []

        def exercise():
            dialog = window.settings.steps.currentWidget()
            assert dialog is not None
            try:
                assert qt.activeModalWidget() is None and dialog.window() is window
                edits = dialog.findChildren(QLineEdit)
                result.append([edit.accessibleName() for edit in edits])
                assert edits[0].hasFocus()
                for edit, value in zip(
                    edits, ["incorrect", "password1", "password2"], strict=True
                ):
                    assert edit.hasFocus()
                    edit.setText(value)
                    QTest.keyClick(edit, Qt.Key.Key_Tab)
                submit = qt.focusWidget()
                assert isinstance(submit, QPushButton)
                assert_visible_button(submit)
                QTest.keyClick(submit, Qt.Key.Key_Space)
                error = dialog.findChild(QLabel, "inlineError")
                assert error is not None
                assert error.isVisible() and "не совпадают" in error.text()
                assert_visible_button(submit)
                result.append("error")
            except Exception as exc:
                result.append(exc)
            finally:
                QTest.keyClick(dialog, Qt.Key.Key_Escape)

        QTimer.singleShot(50, exercise)
        auth._recovery_button.click()
        assert result == [
            ["Код восстановления", "Новый пароль", "Повторите пароль"],
            "error",
        ]
        assert storage.check_admin_password("test-password")
        assert not auth._unlocked
        assert auth._auth_password.accessibleName() == "Пароль"
    finally:
        window.discard_and_close()


def test_unexpected_background_errors_do_not_expose_payload(tmp_path, qt):
    history = History(tmp_path / "history.sqlite3")
    storage = LocalSettings(tmp_path)
    write_json(storage.path, _diagnostics_settings_data())
    window = OperatorWindow(storage, history)

    def fail(_trace):
        raise RuntimeError("PRIVATE") from KeyError("SECRET")

    def failed_job(error):
        job = Future()
        job.set_exception(error)
        return job

    try:
        page = window.settings
        page._start_read(
            "Чтение данных…", fail, lambda _: pytest.fail("unexpected result")
        )
        wait_for(lambda: page._job is None)
        assert "RuntimeError" in page._operation_error.text()
        page.maintenance._copy_last_report()
        text = qt.clipboard().text()
        assert "Чтение данных" in text and "RuntimeError" in text
        window.show()
        window.updates.reports.show_report("Загружаем список изменений…")
        window.updates._notes_job = failed_job(KeyError("SECRET"))
        window.updates._update_job = failed_job(RuntimeError("PRIVATE"))
        window.updates._download_job = failed_job(OSError("PRIVATE"))
        window.updates.collect_update()
        assert "KeyError" in window.updates._notes_text.toPlainText()
        assert "RuntimeError" in page.maintenance._update_diagnostics
        assert "установщик" in page.maintenance._update_status.text()
        text += (
            window.updates._notes_text.toPlainText()
            + page.maintenance._update_diagnostics
            + page.maintenance._update_status.text()
        )
        exchange = window.exchange
        exchange.session.begin(["front"])
        exchange.job_action = "prepare"
        exchange.job = failed_job(RuntimeError("PRIVATE"))
        exchange.collect_results()
        assert "RuntimeError" in exchange.status.text()
        text += exchange.status.text() + str(history.recent())
        window.journal.reload()
        window.journal.copy_report.click()
        wait_for(window.journal.copy_report.isEnabled)
        text += qt.clipboard().text()
        assert "PRIVATE" not in text and "SECRET" not in text
    finally:
        window.discard_and_close()


@pytest.mark.parametrize(
    "stage", ["catalog_notes", "format_upload", "catalog_status", "inside_upload"]
)
def test_exception_after_write_preserves_unknown_result(
    tmp_path, qt, monkeypatch, stage
):
    from shtrih_print_sync.application.results import UploadResult

    storage = LocalSettings(tmp_path)
    write_json(storage.path, _diagnostics_settings_data())
    history = History(tmp_path / "history.sqlite3")
    page = ExchangePage(storage, history)
    writes = []

    def upload(scale, password, products, **kwargs):
        writes.extend(products)
        if stage == "inside_upload":
            raise RuntimeError("PRIVATE")
        return UploadResult(1, 1)

    def fail(*args, **kwargs):
        if stage == "catalog_status":
            raise ValueError("PRIVATE")
        raise RuntimeError("PRIVATE")

    monkeypatch.setattr(jobs, "operation_lock", lambda _: nullcontext())
    monkeypatch.setattr(storage, "get_secret", lambda _: "30")
    monkeypatch.setattr(jobs, "upload_scale", upload)
    monkeypatch.setattr(jobs, "upload_scale_batch", upload)
    if stage != "inside_upload":
        monkeypatch.setattr(jobs, stage, fail)
    try:
        page.session.begin(["front"])
        item = Product(37, 1, "Сыр", 15000)
        page.finish_prepare({"retail": CatalogResult([item], [])}, "")
        page._start_upload(["front"])
        wait_for(lambda: page.job is None)
        assert writes == [item]
        assert len(History(history.path).pending_syncs()) == 1
        assert not page.pending_warning.isHidden()
        assert not page.session.retry_keys and not history.last_successes()
        assert "свер" in page.status.text() and "PRIVATE" not in page.status.text()
    finally:
        page.close()


def test_failed_sync_marker_prevents_device_access(tmp_path, qt, monkeypatch):
    storage = LocalSettings(tmp_path)
    write_json(storage.path, _diagnostics_settings_data())
    history = History(tmp_path / "history.sqlite3")
    page = ExchangePage(storage, history)
    calls = []

    def fail(*args):
        raise sqlite3.OperationalError("PRIVATE")

    monkeypatch.setattr(history, "begin_sync", fail)
    monkeypatch.setattr(storage, "get_secret", lambda key: calls.append(key))
    monkeypatch.setattr(jobs, "operation_lock", lambda _: nullcontext())
    monkeypatch.setattr(
        jobs, "upload_scale", lambda *args, **kwargs: calls.append("write")
    )
    monkeypatch.setattr(
        jobs, "upload_scale_batch", lambda *args, **kwargs: calls.append("batch")
    )
    try:
        page.session.begin(["front"])
        page.finish_prepare(
            {"retail": CatalogResult([Product(1, 1, "Сыр", 1200)], [])}, ""
        )
        page._start_upload(["front"])
        wait_for(lambda: page.job is None)
        assert calls == []
        result = page.session.outcomes["front"]
        assert not result.ok and "Данные не отправлены" in result.message
        assert "PRIVATE" not in result.message and not history.pending_syncs()
    finally:
        page.close()


def test_pending_upload_warns_without_automatic_retry(tmp_path, qt, monkeypatch):
    storage = LocalSettings(tmp_path)
    write_json(storage.path, _diagnostics_settings_data())
    history = History(tmp_path / "history.sqlite3")
    history.begin_sync("front", "Весы А", "old", 0)
    page = ExchangePage(storage, history)
    try:
        assert not page.pending_warning.isHidden()
        assert page.job is None and not page.session.retry_keys
        history.begin_sync("back", "Весы Б", "new", 0)
        page.show()
        page.pending_warning.click()
        page.reports.back.click()
        assert len(history.pending_syncs()) == 2
        page.pending_warning.click()
        page.reports.confirm.click()
        assert not page.pending_warning.isHidden()
        assert len(history.pending_syncs()) == 1
        page.pending_warning.click()
        page.reports.confirm.click()
        assert page.pending_warning.isHidden()
        assert not history.last_successes() and len(history.recent()) == 2
        assert page.job is None and not page.session.retry_keys
    finally:
        page.close()


def test_partial_history_failure_does_not_repeat_upload(tmp_path, qt, monkeypatch):
    storage = LocalSettings(tmp_path)
    write_json(storage.path, _diagnostics_settings_data())
    history = History(tmp_path / "history.sqlite3")
    page = ExchangePage(storage, history)
    record = history.record
    calls = []

    def intermittent(action, *args, **kwargs):
        calls.append(action)
        if action == "sync":
            raise sqlite3.OperationalError("PRIVATE")
        record(action, *args, **kwargs)

    monkeypatch.setattr(history, "record", intermittent)
    try:
        page.session.begin(["front"])
        page.action = "sync"
        page.finish_prepare(
            {"retail": CatalogResult([Product(1, 1, "Сыр", 1200)], [])}, ""
        )
        assert page.session.start_upload(["front"])
        assert page.settings is not None and page.session.upload_run_id is not None
        history.begin_sync(
            journal_target("front", page.settings.scales["front"]),
            "Весы",
            page.session.upload_run_id,
            page.session.upload_attempt,
        )
        page.show_outcome(Outcome("front", "Весы", OutcomeStatus.SUCCESS, "Готово"))
        page.finish_upload()
        assert calls == ["prepare", "sync"] and len(history.pending_syncs()) == 1
        assert not page.session.retry_keys and page.session.outcomes["front"].ok
        assert (
            "Журнал недоступен" in page.status.text()
            and "PRIVATE" not in page.status.text()
        )
    finally:
        page.close()


def test_manual_update_check_shows_banner_and_opens_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: SimpleNamespace(get_password=lambda *_: "test-secret"),
    )
    release = ReleaseCheck("0.2.0", 302)
    release_url = (
        "https://github.com/thegrayfoxxx/shtrih-print-sync/releases/tag/v0.2.0"
    )
    checked: list[str] = []
    gate = Event()

    async def check(current_version: str) -> ReleaseCheck:
        checked.append(current_version)
        gate.wait(timeout=5)
        return release

    notes_requested = 0

    async def notes(update) -> str:
        nonlocal notes_requested
        assert update.version == "0.2.0"
        notes_requested += 1
        if notes_requested > 1:
            raise UpdateCheckError("GitHub не ответил вовремя.")
        return "Изменения <b>показываются текстом</b>."

    opened: list[str] = []

    def open_url(url: QUrl) -> bool:
        opened.append(url.toString())
        return True

    monkeypatch.setattr(
        "shtrih_print_sync.ui.window.installed_version", lambda: "0.1.0"
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.check_for_update", check
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.read_release_notes", notes
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.QDesktopServices",
        SimpleNamespace(openUrl=open_url),
    )
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    window = OperatorWindow(storage, History(tmp_path / "updates.sqlite3"))
    page = window.settings
    window.show()
    try:
        assert window.updates._update_job is None
        assert page.maintenance._update_status.text() == ""
        window.nav_buttons[2].click()
        assert page._auth_panel.isVisible()
        assert not page._editor.isVisible()

        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        assert page._editor.isVisible()
        page.open_section("updates")
        assert page._tabs.currentIndex() == page._maintenance_tab
        assert page._maintenance_tabs.currentIndex() == page._updates_tab
        assert page.maintenance._installed_version.text() == "Текущая версия: 0.1.0"

        page.maintenance._check_update.click()
        wait_for(lambda: checked == ["0.1.0"])
        assert window.updates._update_job is not None
        assert page.maintenance._update_status.text() == "Проверяем обновления…"
        assert not page.maintenance._check_update.isEnabled()
        assert window.isEnabled()

        gate.set()
        wait_for(lambda: window.updates._update_job is None)
        assert page.maintenance._update_status.text() == "Доступна версия 0.2.0."
        assert window.updates.update_message.text() == "Доступна версия 0.2.0."
        assert window.updates.update_notice.isVisible()
        assert window.updates.update_release.isEnabled()
        assert page.maintenance._open_release.isVisible()
        assert page.maintenance._open_release.isEnabled()

        window.updates.update_notes.click()
        wait_for(lambda: window.updates._notes_job is None)
        assert window.updates.reports.report.isVisible()
        assert window.updates.reports.text.window() is window
        assert (
            window.updates._notes_text.toPlainText()
            == "Изменения <b>показываются текстом</b>."
        )
        window.updates.reports.back.click()
        page.maintenance._release_notes.click()
        wait_for(lambda: window.updates._notes_job is None)
        assert "GitHub не ответил" in window.updates._notes_text.toPlainText()
        assert page.maintenance._update_status.text() == "Доступна версия 0.2.0."
        window.updates.reports.back.click()
        page.maintenance._open_release.click()
        window.updates.update_release.click()
        assert opened == [release_url, release_url]
        window.updates.update_later.click()
        assert not window.updates.update_notice.isVisible()
        assert "отложено до перезапуска" in page.maintenance._update_wait.text()
        assert page.maintenance._release_notes.isVisible()
        cached = load_cached_check(tmp_path)
        assert cached is not None and cached.release == release
        page.maintenance._copy_update_diagnostics.click()
        assert "HTTP: 302" in qt.clipboard().text()
        assert "Длительность:" in qt.clipboard().text()
    finally:
        gate.set()
        window.discard_and_close()

    restarted = OperatorWindow(storage, History(tmp_path / "updates.sqlite3"))
    try:
        restarted.updates.start_update_checks()
        assert restarted.updates._update_job is None
        assert checked == ["0.1.0"]
        assert (
            restarted.settings.maintenance._update_status.text()
            == "Доступна версия 0.2.0."
        )
        assert (
            "предыдущей успешной проверки"
            in restarted.settings.maintenance._update_diagnostics
        )

        restarted.updates.check_updates()
        wait_for(lambda: restarted.updates._update_job is None)
        assert checked == ["0.1.0", "0.1.0"]
    finally:
        restarted.discard_and_close()


@pytest.mark.parametrize("manual", [False, True])
def test_install_protects_retry_after_failed_job(tmp_path, monkeypatch, qt, manual):
    storage = LocalSettings(tmp_path)
    config = _diagnostics_settings_data()
    scales = config["scales"]
    assert isinstance(scales, dict)
    scales["back"] = {**scales["front"], "port": 1112, "name": "back"}
    config["scale_groups"] = {"one": {"name": "Прилавок", "members": ["front"]}}
    write_json(storage.path, config)
    now = 100.0
    launched = []
    downloads = []
    installer = tmp_path / "setup.exe"
    monkeypatch.setattr("shtrih_print_sync.ui.exchange.monotonic", lambda: now)
    monkeypatch.setattr("shtrih_print_sync.ui.update_controller.monotonic", lambda: now)
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.installer_target", lambda: tmp_path
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.window.installed_version", lambda: "0.2.6"
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.operation_lock", lambda _: nullcontext()
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.launch_installer",
        lambda path, _: launched.append(path),
    )

    async def prepare(*args, **kwargs):
        return {"retail": CatalogResult([Product(4, 1234, "Яблоки", 12990)], [])}

    def exchange(settings, keys, action, get_secret, progress, result, **kwargs):
        if len(keys) == 2:
            raise RuntimeError("Обрыв обмена")
        result(Outcome("front", "front", OutcomeStatus.SUCCESS, "Тест"))

    async def download(*args, **kwargs):
        downloads.append(installer)
        return installer

    monkeypatch.setattr("shtrih_print_sync.ui.exchange.prepare_upload", prepare)
    monkeypatch.setattr("shtrih_print_sync.ui.exchange.run_scales", exchange)
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.download_update", download
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.verify_downloaded_update", download
    )
    window = OperatorWindow(storage, None)
    window.show()
    page = window.exchange
    try:
        page.select_all()
        page.upload()
        wait_for(lambda: page.job is None)
        assert set(page.session.retry_keys) == {"front", "back"}
        page.scale_group.setCurrentIndex(page.scale_group.findData("one"))
        now += 599
        page.retry()
        wait_for(lambda: page.job is None)
        assert page.session.retry_keys == ["back"] and not page._retry_ready()
        window.updates._update_preferences = replace(
            window.updates._update_preferences, background=True, auto_install=True
        )
        window.updates._show_update_check(
            CachedReleaseCheck(int(time.time()), ReleaseCheck("0.2.7", 302))
        )
        window.updates.refresh()
        assert "повтор" in window.updates.update_wait.text()
        assert window.updates.update_install.isEnabled()
        window.updates.try_install_update()
        assert window.updates._download_job is None and not downloads
        if manual:
            window.updates.update_install.click()
            assert window.updates.reports.confirm.isVisible()
            window.updates.reports.back.click()
            assert (
                not window.updates._manual_install
                and window.updates._download_job is None
            )
            window.updates.defer_update()
            assert not window.updates._install_timer.isActive()
            assert page.session.retry_keys == ["back"]
            window.updates.install_update()
            window.updates.reports.confirm.click()
            wait_for(lambda: window.updates._download_job is None)
            assert downloads == [installer]
            # Новая выгрузка во время обновления требует нового согласия.
            page.select_all()
            page.upload()
            wait_for(lambda: page.job is None)
            window.updates._launch_verified_update(installer)
            assert not launched and "повтор" in window.updates._install_wait_reason()
            window.updates.update_install.click()
            window.updates.reports.confirm.click()
        else:
            window.updates._launch_verified_update(installer)
            assert not launched
            now += 1
            assert not window.updates._install_wait_reason()
            window.updates.try_install_update()
            wait_for(lambda: window.updates._download_job is None)
            assert downloads == [installer]
            now = window.updates._auto_install_after
            window.settings._edited_forms.add("profile")
            window.updates._launch_verified_update(installer)
            assert not launched
            window.settings._edited_forms.clear()
            window.updates.reports.show_report("Описание")
            window.updates._launch_verified_update(installer)
            assert not launched
            window.updates.reports.back.click()
            window.updates.try_install_update()
        wait_for(lambda: bool(launched))
        assert launched == [installer] and not window.updates._install_timer.isActive()
    finally:
        window.updates._update_executor.shutdown(wait=True)
        if window.isVisible():
            window.discard_and_close()


@pytest.mark.parametrize(
    "operation",
    ["download", "verify", "notes", "close", "later", "disable", "portable"],
)
def test_update_job_cannot_apply_after_state_change(
    tmp_path, monkeypatch, qt, operation
):
    entered, finish = Event(), Event()
    launched = []
    installer = tmp_path / "old.exe"
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.installer_target",
        lambda: None if operation == "portable" else tmp_path,
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.window.installed_version", lambda: "0.2.6"
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.operation_lock", lambda _: nullcontext()
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.launch_installer",
        lambda *args: launched.append(args),
    )

    async def download(*args, **kwargs):
        entered.set()
        assert finish.wait(5)
        if "on_progress" in kwargs:
            kwargs["on_progress"](UpdateProgress("OLD PROGRESS"))
        return installer

    async def notes(*args):
        entered.set()
        assert finish.wait(5)
        return "OLD NOTES"

    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.download_update", download
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.verify_downloaded_update", download
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.read_release_notes", notes
    )
    window = OperatorWindow(LocalSettings(tmp_path), None)
    window.show()
    try:
        window.updates._update_preferences = replace(
            window.updates._update_preferences, background=True, auto_install=True
        )
        window.updates._show_update_check(
            CachedReleaseCheck(int(time.time()), ReleaseCheck("0.2.7", 302))
        )
        if operation == "notes":
            window.updates.show_release_notes()
        else:
            if operation != "download":
                window.updates._downloaded_installer = installer
            window.updates.try_install_update()
        if operation == "portable":
            window.updates.install_update()
            assert window.updates._download_job is None and not entered.is_set()
            return
        wait_for(entered.is_set)
        if operation == "later":
            window.updates.defer_update()
        elif operation == "disable":
            window.updates._update_preferences = replace(
                window.updates._update_preferences, background=False
            )
            window.updates.check_background_updates()
            assert not window.updates._background_update_timer.isActive()
        elif operation == "close":
            window.discard_and_close()
        else:
            window.updates._show_update_check(
                CachedReleaseCheck(int(time.time()), ReleaseCheck("0.2.8", 302))
            )
        finish.set()
        window.updates._update_executor.shutdown(wait=True)
        window.updates.collect_update()
        assert not launched and not window.updates._update_timer.isActive()
        if operation in ("download", "verify", "notes"):
            assert window.updates._downloaded_installer is None
            assert "0.2.8" in window.updates.update_message.text()
            assert "OLD NOTES" not in window.updates._notes_text.toPlainText()
            assert not window.updates.reports.report.isVisible()
            assert window.updates.update_install.isEnabled()
        else:
            assert not window.updates._install_timer.isActive()
    finally:
        finish.set()
        window.discard_and_close()


@pytest.mark.parametrize("failure", ["write", "launch", "broken"])
def test_handoff_blocks_automatic_retry(tmp_path, monkeypatch, qt, failure):
    launched = []
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.installer_target", lambda: tmp_path
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.window.installed_version", lambda: "0.2.6"
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.operation_lock", lambda _: nullcontext()
    )

    def launch(*args):
        launched.append(args)
        raise OSError("PRIVATE")

    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.launch_installer", launch
    )
    marker = tmp_path / "update-handoff.json"
    if failure == "broken":
        marker.write_text("{", encoding="utf-8")
    for attempt in range(2):
        window = OperatorWindow(LocalSettings(tmp_path), None)
        window.show()
        try:
            window.updates._update_preferences = replace(
                window.updates._update_preferences, background=True, auto_install=True
            )
            check = CachedReleaseCheck(int(time.time()), ReleaseCheck("0.2.7", 302))
            window.updates._show_update_check(check)
            if attempt == 0 and failure != "broken":
                if failure == "write":
                    marker.mkdir()
                window.updates._launch_verified_update(tmp_path / "setup.exe")
            window.updates.refresh()
            assert window.isVisible() and window.updates.update_release.isVisible()
            assert not window.updates._auto_install_enabled()
            assert not window.updates._install_timer.isActive()
            window.updates.try_install_update()
            assert window.updates._download_job is None
            message = window.updates.update_message.text()
            assert "PRIVATE" not in message and "вручную" in message
            if failure == "launch":
                assert "запустить" in message and "не завершилась" not in message
            else:
                assert "отметку" in message
        finally:
            window.discard_and_close()
    assert len(launched) == (1 if failure == "launch" else 0)


@pytest.mark.parametrize("valid_at_launch", [True, False])
def test_update_download_shows_real_progress_and_waits_for_exchange(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qt: QApplication,
    valid_at_launch: bool,
) -> None:
    download = Event()
    verify = Event()
    finish = Event()
    launched = []
    installer = tmp_path / "setup.exe"
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.installer_target", lambda: tmp_path
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.window.installed_version", lambda: "0.2.6"
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.operation_lock",
        lambda _name: nullcontext(),
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.launch_installer",
        lambda path, target: launched.append((path, target)),
    )

    async def download_update(update, data_directory, *, on_progress):
        on_progress(UpdateProgress("Проверяем подпись…"))
        assert download.wait(timeout=10)
        on_progress(UpdateProgress("Скачиваем…", 2 * 1024**2, 4 * 1024**2))
        assert verify.wait(timeout=10)
        on_progress(UpdateProgress("Проверяем целостность…"))
        assert finish.wait(timeout=10)
        return installer

    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.download_update", download_update
    )
    checked = []

    async def verify_downloaded_update(update, data_directory):
        checked.append(update.version)
        if not valid_at_launch:
            raise UpdateCheckError("Установщик повреждён.")
        return installer

    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.verify_downloaded_update",
        verify_downloaded_update,
    )
    window = OperatorWindow(
        LocalSettings(tmp_path), History(tmp_path / "progress.sqlite3")
    )
    window.show()
    try:
        window.updates._show_update_check(
            CachedReleaseCheck(int(time.time()), ReleaseCheck("0.2.7", 302))
        )
        window.updates.refresh()
        window.updates.update_install.click()
        wait_for(lambda: window.updates.update_message.text() == "Проверяем подпись…")
        download.set()
        message = "Скачиваем установщик: 50% (2,0 из 4,0 МиБ)"
        wait_for(lambda: window.updates.update_message.text() == message)
        assert window.settings.maintenance._update_status.text() == message
        assert window.updates.update_progress.isVisible()
        assert (
            window.updates.update_progress.value()
            == window.settings.maintenance._update_progress.value()
            == 50
        )
        verify.set()
        wait_for(
            lambda: window.updates.update_message.text() == "Проверяем целостность…"
        )
        assert window.updates.update_progress.isHidden()

        window.exchange.session.prepared_keys = ["front"]
        finish.set()
        wait_for(lambda: window.updates._download_job is None)
        window.updates.try_install_update()
        assert "выгрузка ждёт подтверждения" in window.updates.update_wait.text()
        assert not launched
        window.exchange.session.prepared_keys.clear()
        window.updates.try_install_update()
        wait_for(lambda: window.updates._download_job is None)
        assert checked == ["0.2.7"]
        if valid_at_launch:
            assert launched == [(installer, tmp_path)]
            assert not window.isVisible()
        else:
            assert not launched
            assert window.isVisible()
            assert window.updates.update_message.text() == "Установщик повреждён."
    finally:
        download.set()
        verify.set()
        finish.set()
        window.updates._update_executor.shutdown(wait=True)
        if window.isVisible():
            window.discard_and_close()


def test_update_check_failure_keeps_application_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: SimpleNamespace(get_password=lambda *_: "test-secret"),
    )
    message = "GitHub ответил ошибкой HTTP 429."
    checked: list[str] = []
    opened: list[str] = []

    async def check(current_version: str) -> ReleaseCheck:
        checked.append(current_version)
        raise UpdateCheckError(message, http_status=429)

    monkeypatch.setattr(
        "shtrih_print_sync.ui.window.installed_version", lambda: "0.1.0"
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.check_for_update", check
    )
    monkeypatch.setattr(
        "shtrih_print_sync.ui.update_controller.QDesktopServices",
        SimpleNamespace(openUrl=lambda url: opened.append(url.toString()) or True),
    )
    cached = CachedReleaseCheck(12345, ReleaseCheck("0.1.0", 302))
    save_cached_check(tmp_path, cached)
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    window = OperatorWindow(storage, History(tmp_path / "offline.sqlite3"))
    page = window.settings
    window.show()
    try:
        window.nav_buttons[2].click()
        page.auth._auth_password.setText("test-password")
        page.auth._auth_button.click()
        page.open_section("updates")

        page.maintenance._check_update.click()
        wait_for(lambda: window.updates._update_job is None)
        assert checked == ["0.1.0"]
        assert page.maintenance._update_status.text() == message
        assert page.maintenance._check_update.isEnabled()
        assert not window.updates.update_notice.isVisible()
        assert page.maintenance._open_release.isVisible()
        assert page.maintenance._open_release.isEnabled()
        page.maintenance._open_release.click()
        assert opened == [LATEST_RELEASE_URL]
        page.maintenance._copy_update_diagnostics.click()
        assert "HTTP: 429" in qt.clipboard().text()
        assert load_cached_check(tmp_path) == cached
        assert window.isEnabled()
        assert window.nav_buttons[0].isEnabled()

        window.nav_buttons[0].click()
        assert window.pages.currentWidget() is window.exchange
        window.nav_buttons[2].click()
        assert page._auth_panel.isVisible()
        assert not page._editor.isVisible()
    finally:
        window.discard_and_close()
