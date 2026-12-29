"""Handoff to the installer for an installed Windows per-user build.

Only a frozen build on Windows whose executable is exactly the one recorded by
the per-user Inno Setup uninstall entry may update itself. Portable copies,
development checkouts and non-Windows systems never reach the registry and
never start an installer.
"""

from __future__ import annotations

import json
import ntpath
import os
import subprocess
import sys
from pathlib import Path

from ..storage.files import write_json
from .releases import VERSION

# Stable Inno Setup identity. Keep in sync with packaging/windows/ShtrihPrintSync.iss.
APP_ID = "{3A901018-B28A-4C92-B32E-A11CF8589181}"
APP_EXE_NAME = "ShtrihPrintSync.exe"
UNINSTALL_KEY = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_ID}_is1"
INSTALL_LOCATION_VALUE = "InstallLocation"
APP_PATH_VALUE = "Inno Setup: App Path"
UPDATE_SWITCH = "/SHTRIHUPDATE=1"
HANDOFF_FILE = "update-handoff.json"
HANDOFF_READ_ERROR = "Не удалось прочитать отметку обновления. Установите обновление вручную со страницы релизов."
LAUNCH_ERROR = "Не удалось запустить установщик обновления. Установите обновление вручную со страницы релизов."


def save_update_handoff(
    directory: Path, previous: str, target: str, *, launch_failed: bool = False
) -> None:
    """Запомнить последнюю попытку до закрытия старой версии."""
    data: dict[str, object] = {"previous": previous, "target": target}
    if launch_failed:
        data["launch_failed"] = True
    write_json(directory / HANDOFF_FILE, data)


def check_update_handoff(directory: Path, current: str) -> tuple[str | None, str]:
    path = directory / HANDOFF_FILE
    try:
        attempt = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, ""
    except (OSError, ValueError):
        raise ValueError(HANDOFF_READ_ERROR) from None
    if not isinstance(attempt, dict):
        raise ValueError(HANDOFF_READ_ERROR)
    previous, target = attempt.get("previous"), attempt.get("target")
    if (
        not isinstance(previous, str)
        or not VERSION.fullmatch(previous)
        or not isinstance(target, str)
        or not VERSION.fullmatch(target)
        or not isinstance(attempt.get("launch_failed", False), bool)
    ):
        raise ValueError(HANDOFF_READ_ERROR)
    if previous == current and target != current:
        if attempt.get("launch_failed"):
            return target, LAUNCH_ERROR
        return target, (
            f"Установка версии {target} не завершилась. "
            r"Журнал установщика: %TEMP%\Setup Log*.txt."
        )
    try:
        path.unlink()
    except OSError:
        pass
    return (
        None,
        f"Обновление до версии {target} завершено." if target == current else "",
    )


def installer_target() -> Path | None:
    """Return the current per-user installation directory, or ``None``.

    The value is accepted only when the registry path contains exactly the
    running frozen executable. This keeps portable copies on their own data
    and prevents an unrelated installation from being updated.
    """
    if not _is_frozen_windows():
        return None
    executable = Path(sys.executable)
    for raw_location in _registry_install_locations():
        target = _installation_dir(raw_location)
        if target is not None and _candidate_matches(target, executable):
            return target
    return None


def launch_installer(installer: Path, target: Path) -> None:
    """Start a verified local installer for this exact installation.

    The caller is responsible for downloading and verifying the installer
    signature before calling this function. The installer is detached from the
    application process and waits for the application and its PyInstaller
    parent itself, so the caller may exit immediately after this returns.
    """
    if not _is_frozen_windows():
        raise RuntimeError(
            "Self-update is available only in the installed Windows build."
        )

    executable = Path(sys.executable)
    installer_path = _validated_installer(installer)
    target_path = _validated_target(target)
    if _resolved_path(installer_path) == _resolved_path(executable):
        raise ValueError("The installer must not be the running application.")

    arguments = [
        str(installer_path),
        f"/DIR={target_path}",
        # Per-user installs are already non-administrative. This is ignored
        # unless PrivilegesRequiredOverridesAllowed permits it, and it keeps
        # older builds from switching to an administrative install mode.
        "/CURRENTUSER",
        "/SILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        f"/UPDATEPID={os.getpid()}",
        f"/UPDATEPARENTPID={os.getppid()}",
        UPDATE_SWITCH,
    ]
    subprocess.Popen(arguments)


def _is_frozen_windows() -> bool:
    return os.name == "nt" and bool(getattr(sys, "frozen", False))


def _registry_install_locations() -> tuple[str, ...]:
    if os.name != "nt":
        return ()
    import winreg

    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    except OSError:
        return ()
    try:
        locations = []
        for value_name in (INSTALL_LOCATION_VALUE, APP_PATH_VALUE):
            try:
                value, value_type = winreg.QueryValueEx(key, value_name)
            except OSError:
                continue
            if value_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and isinstance(
                value, str
            ):
                locations.append(value)
        return tuple(locations)
    finally:
        key.Close()


def _installation_dir(value: object) -> Path | None:
    if not isinstance(value, str):
        return None
    cleaned = _without_extended_prefix(value.strip().strip('"'))
    if not _is_local_absolute(cleaned):
        return None
    return Path(ntpath.normpath(cleaned))


def _is_local_absolute(value: str) -> bool:
    """Accept a fully qualified local drive path, not a UNC or rooted path."""
    value = _without_extended_prefix(value)
    if not value or not ntpath.isabs(value):
        return False
    if value.startswith(("\\\\", "//")):
        return False
    return bool(ntpath.splitdrive(value)[0])


def _candidate_matches(target: Path, executable: Path) -> bool:
    return _resolved_path(target / APP_EXE_NAME) == _resolved_path(executable)


def _validated_installer(installer: Path) -> Path:
    try:
        path = Path(installer)
    except TypeError:
        raise ValueError("The installer path is invalid.") from None
    if not _is_local_absolute(str(path)) or path.suffix.lower() != ".exe":
        raise ValueError("The installer must be a local absolute .exe file.")
    try:
        path = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise ValueError("The installer file does not exist.") from None
    if not _is_local_absolute(str(path)) or not path.is_file():
        raise ValueError("The installer must be a local absolute .exe file.")
    return path


def _validated_target(target: Path) -> Path:
    try:
        path = Path(target)
    except TypeError:
        raise ValueError("The installation directory is invalid.") from None
    if not _is_local_absolute(str(path)):
        raise ValueError("The installation directory must be a local absolute path.")
    try:
        path = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise ValueError("The installation directory does not exist.") from None
    if not path.is_dir() or not _candidate_matches(path, Path(sys.executable)):
        raise ValueError("The target is not the current installation.")
    return path


def _resolved_path(path: Path) -> str:
    try:
        value = str(path.resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        value = str(path)
    return _normalized_path(value)


def _normalized_path(value: str) -> str:
    value = _without_extended_prefix(value.strip().strip('"'))
    return ntpath.normcase(ntpath.normpath(value)).casefold()


def _without_extended_prefix(value: str) -> str:
    if value.startswith("\\\\?\\UNC\\"):
        return "\\\\" + value[8:]
    if value.startswith(("\\\\?\\", "\\\\.\\")):
        return value[4:]
    return value
