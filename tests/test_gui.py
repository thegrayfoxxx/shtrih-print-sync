import json
import time
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from shtrih_print_sync.catalog import CatalogResult, Product
from shtrih_print_sync.config import ScaleTransport, Settings, parse_settings
from shtrih_print_sync.gui import OperatorWindow, initialize_style
from shtrih_print_sync.jobs import Action, Outcome, SecretReader
from shtrih_print_sync.local import History, LocalSettings, write_json


@pytest.fixture(scope="module")
def qt() -> Iterator[QApplication]:
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("QT_QPA_PLATFORM", "offscreen")
        app = QApplication([])
        initialize_style(app)
        yield app


def wait_for(predicate: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(20)
    assert predicate()


def test_retry_selects_only_failed_scales(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt: QApplication
) -> None:
    monkeypatch.setattr(
        "shtrih_print_sync.local.WinVaultKeyring",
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
    prepared = {"retail": CatalogResult([Product(4, 1234, "Яблоки", 12990)], [])}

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
        prepared: dict[str, CatalogResult | str] | None = None,
        diagnostics_directory: Path | None = None,
    ) -> None:
        assert prepared is not None
        assert prepared["retail"] is catalog
        runs.append(keys.copy())
        on_progress("Выгрузка")
        for key in keys:
            ok = key == "front" or len(runs) > 1
            on_result(
                Outcome(
                    key, settings.scales[key].name, ok, "Тест", "Отчёт без секретов"
                )
            )

    catalog = prepared["retail"]
    monkeypatch.setattr("shtrih_print_sync.gui.prepare_upload", prepare)
    monkeypatch.setattr("shtrih_print_sync.gui.run_scales", exchange)
    monkeypatch.setattr(
        "shtrih_print_sync.admin.operation_lock", lambda _name: nullcontext()
    )

    def diagnose(scale, password, plu, *, trace):
        assert plu == 42 and scale.transport == ScaleTransport.DRIVER
        trace.note("Чтение проверено.")
        return "ПЛУ 42 прочитан."

    monkeypatch.setattr("shtrih_print_sync.admin.diagnose_scale", diagnose)
    history = History(tmp_path / "test.sqlite3")
    window = OperatorWindow(storage, history)
    app = window.exchange
    window.show()

    try:
        for row in range(app.scales.rowCount()):
            target = app.scales.item(row, 0)
            assert target is not None
            target.setCheckState(Qt.CheckState.Checked)
        assert not app.upload_button.isEnabled()
        app.prepare_button.click()
        wait_for(lambda: app.job is None)
        assert runs == []
        assert app.upload_button.isEnabled()
        back = app.scales.item(app.rows["back"], 0)
        assert back is not None
        back.setCheckState(Qt.CheckState.Unchecked)
        assert not app.upload_button.isEnabled()
        app.prepare_button.click()
        wait_for(lambda: app.job is None)
        assert preparations[-1] == ["front"]
        back.setCheckState(Qt.CheckState.Checked)
        app.prepare_button.click()
        wait_for(lambda: app.job is None)
        assert set(preparations[-1]) == {"front", "back"}
        app.upload_button.click()
        assert not app.upload_button.isEnabled()
        wait_for(lambda: app.job is None)
        assert len(runs) == 1 and set(runs[0]) == {"front", "back"}
        assert app.retry_button.isEnabled()
        failed = app.scales.item(app.rows["back"], 3)
        assert failed is not None and failed.text() == "Ошибка · Тест"
        back.setCheckState(Qt.CheckState.Unchecked)
        assert not app.retry_button.isEnabled()
        back.setCheckState(Qt.CheckState.Checked)
        app.retry_button.click()
        wait_for(lambda: app.job is None)
        assert len(runs) == 2 and runs[1] == ["back"]
        assert not app.retry_button.isEnabled()
        assert len(history.last_successes()) == 2
        assert len([row for row in history.recent() if row[2] == "sync"]) == 3

        window.nav_buttons[1].click()
        assert window.pages.currentWidget() is window.journal
        assert window.journal.entries.rowCount() == len(history.recent())
        window.journal.copy_report.click()
        assert qt.clipboard().text() == "Отчёт без секретов"
        window.nav_buttons[2].click()
        assert window.pages.currentWidget() is window.settings
        page = window.settings
        assert page.window() is window
        visible_windows = [
            widget for widget in qt.topLevelWidgets() if widget.isVisible()
        ]
        assert visible_windows == [window]

        page._auth_password.setText("test-password")
        page._auth_button.click()
        assert page._tabs.count() == 4
        page._tabs.setCurrentIndex(2)
        page._open_scale_form(None)
        assert page._scale_transport.currentData() == "udp"
        page._cancel_scale()
        page._open_scale_form("front")
        page._scale_transport.setCurrentIndex(page._scale_transport.findData("driver"))
        page._scale_edits["timeout"].setText("2.5")
        page._save_scale()
        assert page._scales["front"]["transport"] == "driver"
        assert page._scales["front"]["timeout"] == 2.5
        assert (
            parse_settings(storage.read()).scales["front"].transport
            is ScaleTransport.DRIVER
        )
        assert parse_settings(storage.read()).scales["front"].timeout == 2.5
        page._scale_diagnose.click()
        assert page._scale_diagnostics.isVisible()
        page._diagnostic_plu.setText("42")
        page._run_scale_diagnostics()
        wait_for(lambda: not window.settings_busy)
        assert "ПЛУ 42 прочитан" in page._diagnostic_output.toPlainText()
        page._diagnostic_copy.click()
        assert "Канал: driver" in qt.clipboard().text()
        assert "test-secret" not in qt.clipboard().text()
        page._tabs.setCurrentIndex(0)
        page._source_button.click()
        page._source_url.setText("https://example.com/a/sbm/new")
        assert page.dirty

        window.nav_buttons[0].click()
        assert window.pages.currentWidget() is app
        window.nav_buttons[2].click()
        assert page._auth_panel.isVisible()
        page._auth_password.setText("test-password")
        page._auth_button.click()
        assert page._source_url.text() == "https://example.com/a/sbm/new"
        assert not window.close()
        assert window.close_notice.isVisible()
        assert [widget for widget in qt.topLevelWidgets() if widget.isVisible()] == [
            window
        ]
        window.close_discard.click()
        assert not window.isVisible()
    finally:
        app.executor.shutdown(wait=True)
        if window.isVisible():
            app.collect_results()
            window.discard_and_close()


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
        },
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
    rows = {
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
            {"Seq": 1, "Номенклатура_Key": product, "Цена": "129.90"},
            {"Seq": 2, "Номенклатура_Key": retail, "Цена": "12.00"},
            {"Seq": 3, "Номенклатура_Key": retail, "Цена": "13.00"},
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
                if entity == register and query.get("$filter") != [
                    expected_price_filter
                ]:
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
    monkeypatch.setattr("shtrih_print_sync.local.WinVaultKeyring", lambda: vault)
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
            page._auth_password.setText("test-password")
            page._auth_confirm.setText("test-password")
            page._auth_button.click()
            page._source_button.click()
            page._source_url.setText(f"http://127.0.0.1:{server.server_port}/demo")
            page._source_user.setText("reader")
            page._source_password.setText("test-secret")
            page._source_check.click()
            wait_for(lambda: not window.settings_busy)
            assert page._tabs.currentIndex() == page._source_tab
            assert page._wizard.isHidden()
            assert not storage.path.exists()
            assert "1С отвечает" in page._connection_result.text()
            page._save_source()
            assert storage.read()["profiles"] == {}
            assert window.exchange.setup_section == "profiles"
            page.open_section("profiles")
            page._profile_wizard_button.click()
            wait_for(lambda: not window.settings_busy)
            wizard = page._wizard
            assert wizard.isVisible()
            assert wizard.catalog.currentData() == goods
            assert wizard.register.currentData() == register
            assert wizard.price_kind.itemText(1) == "Розничная"
            wizard.price_kind.setCurrentIndex(1)
            assert not wizard.skip_without_kg_price.isChecked()
            wizard.skip_without_kg_price.setChecked(True)
            wizard.next.click()
            wait_for(lambda: not window.settings_busy)
            assert wizard.preview.skipped.count() == 1
            assert "Груши" in wizard.preview.skipped.item(0).text()
            wizard.back.click()
            wizard.assortment_mode.setCurrentIndex(1)
            wizard.load_products.click()
            wait_for(lambda: not window.settings_busy)
            assert wizard.product_list.count() == 2
            wizard.product_search.setText("ябл")
            assert wizard.product_list.count() == 1
            item = wizard.product_list.item(0)
            assert item is not None
            item.setCheckState(Qt.CheckState.Checked)
            wizard.product_search.setText("груш")
            assert wizard.product_list.count() == 1
            wizard.product_search.clear()
            assert wizard.next.isVisible()
            wizard.next.click()
            wait_for(lambda: not window.settings_busy)
            name = wizard.table.item(0, 3)
            assert name is not None and name.text() == "Яблоки"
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
            wizard.confirm.click()
            [(key, saved)] = parse_settings(storage.read()).profiles.items()
            assert window.exchange.setup_section == "scales"
            assert saved.title == "retail_new"
            assert saved.selected_products == (product,)
            assert (
                saved.prices is not None
                and saved.prices.filter == expected_price_filter
                and saved.prices.skip_without_kg_price
            )
            page._profile_edit_button.click()
            wait_for(lambda: not window.settings_busy)
            assert wizard.isVisible()
            title, edited = wizard.proposal()
            assert title == "retail_new"
            assert edited["selected_products"] == [product]
            wizard.profile_name.setText("Фрукты для кассы")
            wizard.next.click()
            wait_for(lambda: not window.settings_busy)
            wizard.agreed.setChecked(True)
            wizard.confirm.click()
            assert (
                parse_settings(storage.read()).profiles[key].title == "Фрукты для кассы"
            )
            assert "test-secret" not in storage.path.read_text(encoding="utf-8")
            assert [
                widget for widget in qt.topLevelWidgets() if widget.isVisible()
            ] == [window]
        finally:
            wait_for(lambda: not window.settings_busy)
            window.discard_and_close()
            server.shutdown()
            worker.join()
