import os

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAccessible
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QLineEdit,
    QPushButton,
    QScrollArea,
)

from shtrih_print_sync.domain.settings import Scale, Settings
from shtrih_print_sync.infrastructure.storage.automation import Device
from shtrih_print_sync.infrastructure.storage.local import LocalSettings
from shtrih_print_sync.ui.settings import automation, maintenance
from shtrih_print_sync.ui.settings.page import SettingsPage
from shtrih_print_sync.ui.settings.service import command


@pytest.fixture
def page(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    storage = LocalSettings(tmp_path)
    storage.set_admin_password("test-password")
    page = SettingsPage(storage)
    page.show()
    page.auth._auth_password.setText("test-password")
    page.auth._auth_button.click()
    assert page.auth._unlocked
    yield page
    page.close()
    page.deleteLater()
    app.processEvents()


def test_empty_setup_routes_and_map_escape(page):
    page.open_section("scales")
    page.scales._setup_profiles.click()
    assert page.profiles._connect_source.isVisible()
    assert not page.profiles._profile_list.isVisible()
    page._map_button.click()
    assert page._map_page.setup.isVisible()
    QTest.keyClick(page._map_page.setup, Qt.Key.Key_Escape)
    assert page._map_page is None and page.profiles._connect_source.isVisible()
    page._map_button.click()
    page._map_page.setup.click()
    assert page.sources._source_button.isVisible() and page._map_page is None
    assert page._job is None and not page.dirty


@pytest.mark.parametrize("confirm", [False, True])
def test_import_requires_final_review(page, confirm):
    applied = []
    seen = []

    def exercise():
        step = page.steps.currentWidget()
        try:
            edit = step.findChild(QLineEdit)
            edit.setText("test")
            buttons = {b.text(): b for b in step.findChildren(QPushButton)}
            buttons["Проверить замену"].click()
            seen.append((edit.isVisible(), bool(applied)))
            buttons["Назад"].click()
            seen.append((edit.isVisible(), bool(applied)))
            buttons["Проверить замену"].click()
            if confirm:
                buttons["Заменить настройки"].click()
        finally:
            if not applied:
                QTest.keyClick(step, Qt.Key.Key_Escape)

    QTimer.singleShot(0, exercise)
    accepted = page._secret_dialog(
        "Импорт", "Проверка", [("Пароль", True)], "Заменить настройки", applied.append
    )
    assert seen == [(False, False), (True, False)]
    assert accepted == confirm
    assert applied == ([["test"]] if confirm else [])


def test_escape_keeps_draft_and_lock_clears_credentials(page):
    page.open_section("source")
    source = page.sources
    source._source_button.click()
    QTest.keyClicks(source._source_title_edit, "Shop")
    source._source_password.setText("secret")
    source._source_user.setText("reader")
    assert page.dirty
    QTimer.singleShot(
        0, lambda: QTest.keyClick(page.steps.currentWidget(), Qt.Key.Key_Escape)
    )
    QTest.keyClick(source._source_title_edit, Qt.Key.Key_Escape)
    assert source._source_form.isVisible() and page.dirty
    page.leave()
    assert not source._source_password.text() and not source._source_user.text()
    page.auth._auth_password.setText("test-password")
    page.auth._auth_button.click()
    assert source._source_title_edit.text().endswith("Shop")


def test_automation_editor_requires_admin_and_explicit_device(page, monkeypatch):
    settings = Settings(
        {}, {}, {"front": Scale("Весы", "localhost", 1111, 0, "unused", "fruit")}
    )
    monkeypatch.setattr(automation, "parse_settings", lambda raw: settings)
    page.open_section("automation")
    panel = page.automation
    assert panel.isVisible() and panel.window() is page
    assert page._maintenance_tabs.tabText(page._automation_tab) == "Автовыгрузка"
    assert not panel.buttons["Включить"].isEnabled()
    panel.buttons["Добавить"].click()
    editor = panel.editor
    assert editor is not None and editor.window() is page and page.dirty
    assert not panel.overview.isVisible()
    editor.name.setText("Утро")
    editor.mode.setCurrentIndex(2)
    editor.minutes.setValue(23)
    editor.save.click()
    assert "выберите весы" in editor.error.text()
    editor.targets.item(0).setCheckState(Qt.CheckState.Checked)
    editor.save.click()
    assert editor.spec.scales == ("front",)
    assert editor.spec.mode == "changes" and editor.spec.minutes == 23
    assert not editor.spec.delete_missing
    assert panel.editor is None and not page.dirty
    assert not panel.buttons["Включить"].isEnabled()
    assert "23 мин" in panel.report.text()
    key = panel.selected_rule()
    assert panel.rules.rowCount() == 1
    assert panel.rules.item(0, 0).text() == "Утро"
    assert "Весы (front)" in panel.report.text()
    panel.buttons["Отключить"].click()
    assert panel.store.read().rules[key].phase == "off"
    panel.buttons["Изменить"].click()
    panel.editor.name.setText("Черновик")
    panel.editor.cancel.click()
    assert panel.store.read().rules[key].spec.name == "Утро"
    panel.buttons["Удалить"].click()
    assert panel.prompt.isVisible() and panel.prompt.window() is page
    panel.back.click()
    assert key in panel.store.read().rules
    panel.buttons["Удалить"].click()
    page.auth._lock()
    assert not panel.isEnabled() and not panel.isVisible()
    assert panel.pending is None
    assert key in panel.store.read().rules


@pytest.mark.parametrize("count", [5, 30])
def test_schedule_table_keeps_identity_and_handles_removed_rule(page, count):
    page.open_section("automation")
    panel = page.automation
    with panel.store.edit() as state:
        for index in range(count):
            spec = automation.Schedule(
                "Утро", "changes", scales=(f"scale{index}",), start=1320, end=120
            )
            state.rules[str(index)] = automation.Rule(spec, "test", phase="on")
    panel._reload(None)
    assert panel.rules.rowCount() == count
    panel.rules.selectRow(3)
    key = panel.selected_rule()
    assert key is not None
    assert f"scale{key}" in panel.report.text()
    assert "Проверка" in panel.rules.item(3, 1).text()
    panel._reload(key)
    assert panel.selected_rule() == key
    with panel.store.edit() as state:
        del state.rules[key]
    panel._reload(key)
    assert panel.selected_rule() is None
    assert not panel.buttons["Удалить"].isEnabled()
    panel._reload(None)
    assert panel.selected_rule() is None


def test_automation_empty_target_links_to_scales_inside_settings(page):
    page.open_section("automation")
    panel = page.automation
    panel.buttons["Добавить"].click()
    assert panel.setup.isVisible() and not page.dirty
    panel.setup.click()
    assert page._tabs.currentIndex() == page._scales_tab
    assert not page.scales._scale_edit.isEnabled()
    assert not page.scales._scale_remove.isEnabled()


def test_review_targets_selected_scale_and_rejects_stale_confirmation(page):
    panel = page.automation
    for address in ("front", "back"):
        panel.store.save(address, Device(hold="Нет результата"))
    page.open_section("automation")
    assert panel.held.isVisible()
    panel.held.setCurrentIndex(panel.held.findData("back"))
    panel.buttons["Сверка ПЛУ"].click()
    assert "back" in panel.question.text()
    panel.store.save("back", Device(hold="Новая запись"))
    panel.confirm.click()
    assert "изменилось" in panel.status.text()
    assert panel.store.devices()["back"].hold == "Новая запись"
    panel.buttons["Сверка ПЛУ"].click()
    panel.confirm.click()
    assert not panel.store.devices()["back"].hold
    assert panel.store.devices()["front"].hold
    assert not panel.held.isVisible()


def test_automation_actions_follow_verified_plan(page):
    panel = page.automation
    spec = automation.Schedule("Утро", "changes", scales=("front",))
    panel.store.request("test", spec, automation.fingerprint(page.storage.read()))
    page.open_section("automation")
    assert panel.buttons["Отключить"].text() == "Отменить проверку"
    assert not panel.buttons["Проверить"].isVisible()
    with panel.store.edit() as state:
        state.rules["test"].phase = "ready"
        state.rules["test"].preview = {"front": "plan"}
    panel._refresh_test()
    assert panel.buttons["Включить"].isVisible()
    panel.buttons["Включить"].click()
    assert panel.store.read().rules["test"].phase == "ready"
    panel.confirm.click()
    assert panel.store.read().rules["test"].phase == "on"
    assert not panel.buttons["Включить"].isVisible()
    panel.buttons["Пауза 30 мин"].click()
    assert panel.buttons["Возобновить"].isVisible()
    assert not panel.buttons["Пауза 30 мин"].isVisible()
    panel.buttons["Возобновить"].click()
    assert panel.buttons["Пауза 30 мин"].isVisible()
    panel.buttons["Проверить"].click()
    page.open_section("password")
    assert panel.pending is None
    assert panel.store.read().rules["test"].phase == "on"


def test_settings_actions_fit_narrow_window(page):
    page.resize(516, 440)
    for section, action in (
        ("scales", page.scales._label_check),
        ("updates", page.maintenance._copy_update_diagnostics),
    ):
        page.open_section(section)
        for _ in range(4):
            QApplication.processEvents()
        scroll = (
            page._scales_scroll
            if section == "scales"
            else page._maintenance_tabs.currentWidget()
        )
        assert scroll.horizontalScrollBar().maximum() == 0
        assert action.height() >= action.minimumSizeHint().height()
        assert action.width() >= action.minimumSizeHint().width()


def test_schedule_footer_stays_visible_and_draft_survives_lock(page, monkeypatch):
    settings = Settings(
        {}, {}, {"front": Scale("Весы", "localhost", 1111, 0, "unused", "fruit")}
    )
    monkeypatch.setattr(automation, "parse_settings", lambda raw: settings)
    page.resize(516, 530)
    page.open_section("automation")
    panel = page.automation
    panel.buttons["Добавить"].click()
    editor = panel.editor
    editor.name.setText("Вечер")
    QApplication.processEvents()
    scroll = page._maintenance_tabs.currentWidget().findChild(QScrollArea)
    assert scroll.horizontalScrollBar().maximum() == 0
    scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
    for button in (editor.save, editor.cancel):
        assert button.isVisible() and button.window() is page
        assert page.rect().contains(button.mapTo(page, button.rect().bottomRight()))
    page.leave()
    assert page.dirty and not editor.save.isVisible()
    page.auth._auth_password.setText("test-password")
    page.auth._auth_button.click()
    assert editor.name.text() == "Вечер" and editor.save.isEnabled()
    editor.cancel.click()
    assert not page.dirty and not panel.navigation.isVisible()
    assert scroll.verticalScrollBar().value() == 0


def test_service_controls_follow_windows_state_and_require_confirmation(
    page, monkeypatch
):
    page.open_section("automation")
    panel = page.automation.service
    requested = []
    monkeypatch.setattr(panel, "_run", requested.append)
    for status, expected in (
        ("Absent", {"Install"}),
        ("Running", {"Stop", "Remove"}),
        ("Stopped", {"Start", "Remove"}),
    ):
        panel.pending = "Status"
        panel._show_result(0, status)
        assert {k for k, b in panel.buttons.items() if not b.isHidden()} == expected
    panel.buttons["Start"].click()
    assert page.automation.prompt.isVisible()
    page.automation.back.click()
    assert not requested
    panel.buttons["Start"].click()
    page.automation.confirm.click()
    assert requested == ["Start"]
    panel._show_result(20, "")
    assert "Ошибка" in panel.text.text()


def test_service_command_uses_fixed_actions_and_no_password(tmp_path):
    path = tmp_path / "shop's manager.exe"
    script = command("Install", path)
    assert "shop''s manager.exe" in script and "-Verb RunAs" in script
    assert "password" not in script.lower() and "/OWNER=$sid" in script
    assert "RunAs" not in command("Status", path)
    with pytest.raises(ValueError):
        command("Invalid", path)


def test_settings_accessible_names_identify_controls_even_without_selection(page):
    fields = [
        (page.sources._source_list, "Подключения к 1С"),
        (page.sources._mapping_list, "Сопоставления полей выбранной базы 1С"),
        (page.profiles._profile_list, "Профили ассортимента"),
        (page.profiles._profile_id, "Идентификатор профиля"),
        (page.profiles._profile_source, "Источник 1С"),
        (page.profiles._profile_mapping, "Сопоставление полей 1С"),
        (page.scales._scale_list, "Весы"),
        (page.scales._scale_transport, "Способ связи"),
        (page.scales._scale_profile, "Ассортимент"),
        (page.scales._scale_enabled, "Включить в выгрузку"),
        (page.scales._scale_udp_read_retries, "Повторы чтения при таймауте UDP"),
        (page.scale_groups._scale_group_list, "Группы весов"),
        (page.maintenance._log_level, "Уровень технических журналов"),
    ]
    for widget, expected in fields:
        interface = QAccessible.queryAccessibleInterface(widget)
        assert interface is not None
        if isinstance(widget, QComboBox):
            assert interface.text(QAccessible.Text.Description).startswith(
                expected + "."
            )
            assert interface.text(QAccessible.Text.Value) == widget.currentText()
        else:
            assert interface.text(QAccessible.Text.Name) == expected


def test_leave_clears_password_and_preserves_diagnostics_draft(page):
    page.open_section("diagnostics")
    page.maintenance._log_limit.setValue(7)
    page.open_section("password")
    page.auth._password_new.setText("new-password")
    page.auth._password_confirm.setText("new-password")
    page.leave()
    assert not page.auth._password_new.text()
    assert not page.auth._password_confirm.text()
    assert not page.auth._unlocked
    page.open()
    assert not page.auth._auth_password.text()
    page.auth._auth_password.setText("test-password")
    page.auth._auth_button.click()
    assert page.auth._unlocked
    assert page.dirty
    assert page.maintenance._log_limit.value() == 7


@pytest.mark.parametrize("section", ["diagnostics", "updates"])
def test_maintenance_failure_keeps_draft_until_retry(page, monkeypatch, section):
    def fail(*args):
        raise OSError("disk full")

    panel = page.maintenance
    page.open_section(section)
    events = []
    if section == "updates":
        panel._background_updates.toggle()
        save = panel._updates_save
        writer = "save_update_preferences"
        page.update_preferences_saved.connect(lambda: events.append(section))
    else:
        panel._log_limit.setValue(7)
        save = panel._diagnostics_save
        writer = "save_log_settings"
        page.diagnostics_saved.connect(lambda: events.append(section))
    assert page.dirty
    page.open_section("password")
    page.open_section(section)
    page._set_running(True)
    assert not save.isEnabled()
    page._set_running(False)
    with monkeypatch.context() as patch:
        patch.setattr(maintenance, writer, fail)
        save.click()
    assert page.dirty and not events
    save.click()
    assert events == [section]
    assert not page.dirty


def test_source_cancel_failure_and_reopen(page, monkeypatch):
    sources = page.sources
    sources._open_source_form(new=True)
    sources._source_password.setText("cancelled")
    sources._cancel_source()
    assert not sources._source_password.text()
    assert not page.dirty
    sources._open_source_form(new=True)
    sources._source_url.setText("https://example.com/base")
    sources._source_user.setText("user")
    sources._source_password.setText("secret")
    sources._source_title_edit.setText("Тест")
    page.open_section("scales")
    page.open_section("source")
    assert page.dirty
    page._set_running(True)
    assert not sources._source_check.isEnabled()
    page._set_running(False)

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(page.storage, "save", fail)
    sources._save_source()
    assert page.dirty and not page.service.sources
    assert not page.service.pending
    monkeypatch.setattr(page.storage, "save", lambda *args, **kwargs: None)
    sources._save_source()
    assert not page.dirty
    sources._open_source_form(next(iter(page.service.sources)))
    assert sources._source_title_edit.text() == "Тест"
    assert not sources._source_password.text()
