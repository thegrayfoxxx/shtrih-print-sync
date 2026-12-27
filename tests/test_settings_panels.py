import os

import pytest
from PySide6.QtWidgets import QApplication

from shtrih_print_sync.admin import SettingsPage
from shtrih_print_sync.local import LocalSettings
from shtrih_print_sync.ui.settings import maintenance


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
