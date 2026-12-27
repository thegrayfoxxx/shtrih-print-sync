"""Согласованная запись настроек и ссылок на учётные данные."""

import json
from collections.abc import Callable, Mapping
from pathlib import Path

from filelock import FileLock, Timeout

from ...domain.settings import Settings
from ...domain.validation import section
from .config import parse_settings
from .credentials import CLEANUP_WARNING, WindowsCredentials
from .files import write_json
from .migrations import normalize_sources

SETTINGS_LOCK_TIMEOUT = 1.0


def credential_refs(data: Mapping[str, object]) -> set[str]:
    normalized = normalize_sources(data)
    sources = section(normalized.get("sources"), "sources")
    scales = section(normalized.get("scales", {}), "scales")
    refs: list[object] = []
    for key, value in sources.items():
        source = section(value, f"sources.{key}")
        refs.extend((source.get("username_env"), source.get("password_env")))
    refs.extend(
        section(scale, key).get("password_env") for key, scale in scales.items()
    )
    return {ref for ref in refs if isinstance(ref, str) and ref}


def _check_disabled_scales(
    current: Mapping[str, object],
    data: Mapping[str, object],
    settings: Settings,
    reviewed: frozenset[str],
) -> None:
    """Старые ошибки допустимы только для неизменённых или проверенных весов."""
    if not settings.disabled_scale_errors:
        return
    old_scales = section(current.get("scales", {}), "scales")
    new_scales = section(data.get("scales", {}), "scales")
    old_profiles = section(current.get("profiles", {}), "profiles")
    for key, reason in settings.disabled_scale_errors.items():
        if key in reviewed:
            continue
        entry = section(new_scales[key], key)
        profile = entry.get("profile")
        removed = (
            isinstance(profile, str)
            and profile in old_profiles
            and profile not in settings.profiles
        )
        if entry != old_scales.get(key) or removed:
            raise ValueError(f"Исправьте отключённые весы «{key}». {reason}")


class SettingsStore:
    def __init__(
        self,
        path: Path,
        credentials: WindowsCredentials,
        *,
        writer: Callable[[Path, Mapping[str, object]], None] = write_json,
    ) -> None:
        self.path = path
        self.credentials = credentials
        self._write = writer

    def get_secret(self, key: str) -> str:
        return self.credentials.get_secret(key)

    def read(self) -> dict[str, object]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"source": {}, "profiles": {}, "scales": {}}
        if not isinstance(data, dict):
            raise ValueError("Локальный файл настроек повреждён.")
        return data

    def _settings_lock(self) -> FileLock:
        return FileLock(
            self.path.with_name("settings.lock"), timeout=SETTINGS_LOCK_TIMEOUT
        )

    def save(
        self,
        data: Mapping[str, object],
        pending: Mapping[str, str],
        *,
        reviewed_disabled: frozenset[str] = frozenset(),
    ) -> str | None:
        """После фиксации вернуть предупреждение, при откате дополнить исходную ошибку."""
        settings = parse_settings(data)
        required = credential_refs(data)
        try:
            with self._settings_lock():
                current = self.read()
                _check_disabled_scales(current, data, settings, reviewed_disabled)
                previous = credential_refs(current)
                if previous.intersection(pending):
                    raise ValueError(
                        "Для новых учётных данных требуется новый идентификатор."
                    )
                for key in required - pending.keys():
                    self.get_secret(key)
                created: list[str] = []
                try:
                    for key in required.intersection(pending):
                        self.credentials.set_secret(key, pending[key])
                        created.append(key)
                    self._write(self.path, data)
                except (OSError, ValueError) as error:
                    if not self.credentials.remove_secrets(created):
                        error.add_note(CLEANUP_WARNING)
                    raise
                if not self.credentials.remove_secrets(previous - required):
                    return CLEANUP_WARNING
                return None
        except Timeout:
            raise ValueError(
                "Не удалось сохранить настройки: настройки заняты другим процессом."
            ) from None
