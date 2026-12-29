import ntpath
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from shtrih_print_sync.infrastructure.updates import windows as windows_updates

INSTALL_DIR = r"X:\Test Install\ShtrihPrintSync"
EXECUTABLE = INSTALL_DIR + r"\ShtrihPrintSync.exe"
INSTALLER = r"X:\Test Downloads\ShtrihPrintSync-Setup.exe"


def test_handoff_requires_writable_directory(tmp_path):
    with pytest.raises(OSError):
        windows_updates.save_update_handoff(tmp_path / "missing", "0.2.7", "0.2.8")


@pytest.mark.parametrize(
    "text", ["{", "[]", '{"target":"0.2.8"}', '{"previous":"0.2.7","target":"PRIVATE"}']
)
def test_damaged_handoff_is_not_a_success(tmp_path, text):
    path = tmp_path / windows_updates.HANDOFF_FILE
    path.write_text(text, encoding="utf-8")
    for _ in range(2):
        with pytest.raises(ValueError, match="отметку") as failure:
            windows_updates.check_update_handoff(tmp_path, "0.2.7")
        assert "PRIVATE" not in str(failure.value)
        assert path.read_text(encoding="utf-8") == text


def test_handoff_failure_persists_until_version_changes(tmp_path: Path) -> None:
    windows_updates.save_update_handoff(tmp_path, "0.2.7", "0.2.8")
    for _ in range(2):
        failed, note = windows_updates.check_update_handoff(tmp_path, "0.2.7")
        assert failed == "0.2.8"
        assert "Установка версии 0.2.8 не завершилась" in note
    assert windows_updates.check_update_handoff(tmp_path, "0.2.8") == (
        None,
        "Обновление до версии 0.2.8 завершено.",
    )
    assert windows_updates.check_update_handoff(tmp_path, "0.2.8") == (None, "")


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_updates, "_is_frozen_windows", lambda: True)
    monkeypatch.setattr(windows_updates.sys, "executable", EXECUTABLE)
    monkeypatch.setattr(
        windows_updates,
        "_resolved_path",
        lambda path: windows_updates._normalized_path(str(path)),
    )


def test_installer_target_accepts_current_installed_executable(
    installed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        windows_updates, "_registry_install_locations", lambda: (INSTALL_DIR,)
    )

    assert windows_updates.installer_target() == Path(INSTALL_DIR)


def test_installer_target_allows_custom_install_location(
    installed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom = r"D:\Tools\Shtrih Print Sync"
    monkeypatch.setattr(
        windows_updates.sys, "executable", custom + r"\ShtrihPrintSync.exe"
    )
    monkeypatch.setattr(
        windows_updates, "_registry_install_locations", lambda: (custom + "\\",)
    )

    assert windows_updates.installer_target() == Path(custom)


def test_installer_target_falls_back_to_inno_app_path(
    installed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        windows_updates,
        "_registry_install_locations",
        lambda: (r"C:\Old\ShtrihPrintSync", INSTALL_DIR),
    )

    assert windows_updates.installer_target() == Path(INSTALL_DIR)


def test_installer_target_rejects_foreign_executable(
    installed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        windows_updates,
        "_registry_install_locations",
        lambda: (r"C:\Other\ShtrihPrintSync",),
    )

    assert windows_updates.installer_target() is None


@pytest.mark.parametrize(
    "location",
    [
        pytest.param("", id="empty"),
        pytest.param("ShtrihPrintSync", id="relative"),
        pytest.param(r"C:relative", id="drive-relative"),
        pytest.param(r"\ShtrihPrintSync", id="rooted-without-drive"),
        pytest.param(r"\\server\share\ShtrihPrintSync", id="unc"),
        pytest.param("//server/share/ShtrihPrintSync", id="unc-forward-slashes"),
    ],
)
def test_installer_target_rejects_non_local_absolute_location(
    installed: None, monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    monkeypatch.setattr(
        windows_updates, "_registry_install_locations", lambda: (location,)
    )

    assert windows_updates.installer_target() is None


def test_installer_target_accepts_extended_length_local_path(
    installed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        windows_updates,
        "_registry_install_locations",
        lambda: ("\\\\?\\" + INSTALL_DIR,),
    )

    assert windows_updates.installer_target() == Path(INSTALL_DIR)


def test_installer_target_has_no_side_effects_when_not_frozen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(windows_updates, "_is_frozen_windows", lambda: False)
    monkeypatch.setattr(
        windows_updates,
        "_registry_install_locations",
        lambda: pytest.fail("portable build must not read the registry"),
    )

    assert windows_updates.installer_target() is None


def test_registry_locations_use_per_user_uninstall_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[tuple[object, str]] = []

    class Key:
        def Close(self) -> None:
            pass

    fake_winreg: Any = types.ModuleType("winreg")
    root_key = object()
    fake_winreg.HKEY_CURRENT_USER = root_key
    fake_winreg.REG_SZ = 1
    fake_winreg.REG_EXPAND_SZ = 2
    fake_winreg.OpenKey = lambda root, key: opened.append((root, key)) or Key()
    fake_winreg.QueryValueEx = lambda key, name: (
        INSTALL_DIR + "\\" if name == "InstallLocation" else INSTALL_DIR,
        1,
    )

    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)
    monkeypatch.setattr(windows_updates, "os", SimpleNamespace(name="nt"))

    assert windows_updates._registry_install_locations() == (
        INSTALL_DIR + "\\",
        INSTALL_DIR,
    )
    assert opened == [(root_key, windows_updates.UNINSTALL_KEY)]


def test_launch_installer_passes_update_contract(
    installed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[list[str]] = []

    def fake_popen(arguments: list[str]) -> None:
        started.append(arguments)

    monkeypatch.setattr(
        windows_updates, "_validated_installer", lambda path: Path(INSTALLER)
    )
    monkeypatch.setattr(
        windows_updates, "_validated_target", lambda path: Path(INSTALL_DIR)
    )
    monkeypatch.setattr(windows_updates.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(windows_updates.os, "getpid", lambda: 4242)
    monkeypatch.setattr(windows_updates.os, "getppid", lambda: 4141)

    windows_updates.launch_installer(Path(INSTALLER), Path(INSTALL_DIR))

    assert started == [
        [
            INSTALLER,
            f"/DIR={INSTALL_DIR}",
            "/CURRENTUSER",
            "/SILENT",
            "/SUPPRESSMSGBOXES",
            "/NORESTART",
            "/UPDATEPID=4242",
            "/UPDATEPARENTPID=4141",
            "/SHTRIHUPDATE=1",
        ]
    ]


def test_launch_installer_has_no_side_effects_when_not_frozen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(windows_updates, "_is_frozen_windows", lambda: False)
    monkeypatch.setattr(
        windows_updates.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("portable build must not launch anything"),
    )

    with pytest.raises(RuntimeError):
        windows_updates.launch_installer(Path(INSTALLER), Path(INSTALL_DIR))


def test_launch_installer_rejects_running_executable_as_installer(
    installed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        windows_updates, "_validated_installer", lambda path: Path(EXECUTABLE)
    )
    monkeypatch.setattr(
        windows_updates, "_validated_target", lambda path: Path(INSTALL_DIR)
    )
    monkeypatch.setattr(
        windows_updates.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("the app must not launch itself"),
    )

    with pytest.raises(ValueError):
        windows_updates.launch_installer(Path(EXECUTABLE), Path(INSTALL_DIR))


def test_normalized_path_is_case_and_separator_insensitive() -> None:
    expected = windows_updates._normalized_path(EXECUTABLE)

    assert (
        windows_updates._normalized_path(
            "x:/test install/shtrihprintsync/SHTRIHPRINTSYNC.EXE"
        )
        == expected
    )
    assert windows_updates._normalized_path(
        str(Path(INSTALL_DIR) / ".." / "ShtrihPrintSync")
    ) == windows_updates._normalized_path(INSTALL_DIR)
    assert ntpath.normcase(EXECUTABLE).casefold() == expected
