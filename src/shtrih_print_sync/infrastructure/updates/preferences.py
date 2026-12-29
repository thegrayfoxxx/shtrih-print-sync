"""Локальные настройки проверки и установки обновлений."""

import json
from dataclasses import dataclass
from pathlib import Path

from ..storage.files import write_json

SETTINGS_FILE = "update-settings.json"


@dataclass(frozen=True)
class UpdatePreferences:
    background: bool = True
    auto_install: bool = False


def _flag(data: dict[str, object], key: str, default: bool) -> bool:
    value = data.get(key, default)
    return value if type(value) is bool else default


def load_update_preferences(directory: Path) -> UpdatePreferences:
    defaults = UpdatePreferences()
    try:
        data = json.loads((directory / SETTINGS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # Повреждение настроек обновлений не должно блокировать программу.
        return defaults
    if not isinstance(data, dict):
        return defaults
    background = _flag(data, "background", defaults.background)
    auto_install = _flag(data, "auto_install", defaults.auto_install)
    return UpdatePreferences(
        background=background,
        auto_install=auto_install and background,
    )


def save_update_preferences(directory: Path, preferences: UpdatePreferences) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    write_json(
        directory / SETTINGS_FILE,
        {
            "background": preferences.background,
            "auto_install": preferences.auto_install,
        },
    )
