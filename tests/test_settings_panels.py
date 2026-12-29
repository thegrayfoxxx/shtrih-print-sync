import os

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QAccessible
from PySide6.QtWidgets import QApplication, QComboBox, QMessageBox

from shtrih_print_sync.domain.settings import Scale, Settings
from shtrih_print_sync.infrastructure.storage.local import LocalSettings
from shtrih_print_sync.ui.settings import maintenance
from shtrih_print_sync.ui.settings.automation import AutomationDialog, RuleEditor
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


def test_automation_editor_requires_admin_and_explicit_device(page):
    settings = Settings(
        {}, {}, {"front": Scale("Весы", "localhost", 1111, 0, "unused", "fruit")}
    )
    editor = RuleEditor(settings, None, page)
    editor.name.setText("Утро")
    editor.mode.setCurrentIndex(2)
    editor.minutes.setValue(23)
    editor._submit()
    assert "выберите весы" in editor.error.text()
    editor.targets.item(0).setCheckState(Qt.CheckState.Checked)
    editor._submit()
    assert editor.spec.scales == ("front",)
    assert editor.spec.mode == "changes" and editor.spec.minutes == 23
    assert not editor.spec.delete_missing
    dialog = AutomationDialog(page.storage, page)
    assert not dialog.buttons["Включить"].isEnabled()
    dialog.store.request("test", editor.spec, "config")
    dialog._reload("test")
    assert not dialog.buttons["Включить"].isEnabled()
    assert "23 мин" in dialog.report.toPlainText()
    dialog.buttons["Отключить"].click()
    assert dialog.store.read().rules["test"].phase == "off"
    page.auth._lock()
    assert (
        not page._automation_button.isEnabled()
        or not page._automation_button.isVisible()
    )


def test_service_controls_follow_windows_state_and_require_confirmation(
    page, monkeypatch
):
    dialog = AutomationDialog(page.storage, page)
    panel = dialog.service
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
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No
    )
    panel.buttons["Start"].click()
    assert not requested
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
    )
    panel.buttons["Start"].click()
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
