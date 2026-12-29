"""Локальные настройки технического журнала."""

import json
from dataclasses import dataclass
from pathlib import Path

from ..storage.files import write_json

LOG_LEVELS = ("ERROR", "WARNING", "INFO", "DEBUG")
MIN_LOG_MIB = 1
MAX_LOG_MIB = 500
SETTINGS_FILE = "diagnostics-settings.json"


@dataclass(frozen=True)
class LogSettings:
    level: str = "INFO"
    max_mib: int = 50

    def __post_init__(self) -> None:
        if self.level not in LOG_LEVELS:
            raise ValueError(
                "Выберите уровень журнала: ERROR, WARNING, INFO или DEBUG."
            )
        if (
            type(self.max_mib) is not int
            or not MIN_LOG_MIB <= self.max_mib <= MAX_LOG_MIB
        ):
            raise ValueError(
                f"Размер журнала: целое число от {MIN_LOG_MIB} до {MAX_LOG_MIB} МиБ."
            )


def load_log_settings(directory: Path) -> LogSettings:
    defaults = LogSettings()
    try:
        data = json.loads((directory / SETTINGS_FILE).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return LogSettings(
                data.get("level", defaults.level), data.get("max_mib", defaults.max_mib)
            )
    except (OSError, ValueError):
        # Повреждение настроек журнала не должно блокировать обмен.
        pass
    return defaults


def save_log_settings(directory: Path, settings: LogSettings) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    write_json(
        directory / SETTINGS_FILE,
        {"level": settings.level, "max_mib": settings.max_mib},
    )
