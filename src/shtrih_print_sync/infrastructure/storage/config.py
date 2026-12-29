"""Чтение TOML и сборка конфигурации из документа TOML или JSON."""

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path

from ...domain.settings import Scale, Settings
from ...domain.validation import flag, load_scale_groups, section
from .decoding import load_profile, load_scale, load_source
from .migrations import normalize_mappings, resolve_validated_profile


def load_settings(path: Path) -> Settings:
    with path.open("rb") as file:
        return parse_settings(tomllib.load(file))


def parse_settings(data: Mapping[str, object]) -> Settings:
    normalized = normalize_mappings(data)
    raw_sources = section(normalized.get("sources"), "sources")
    sources = {
        key: load_source(section(value, f"sources.{key}"))
        for key, value in raw_sources.items()
    }
    raw_mappings = section(normalized.get("mappings"), "mappings")
    profiles = {
        key: load_profile(
            resolve_validated_profile(section(value, key), raw_mappings),
            path=f"profiles.{key}",
        )
        for key, value in section(normalized.get("profiles"), "profiles").items()
    }
    for key, profile in profiles.items():
        if profile.source_id not in sources:
            raise ValueError(
                f"Профиль «{key}»: источник 1С «{profile.source_id}» не найден."
            )
    scales: dict[str, Scale] = {}
    disabled_errors: dict[str, str] = {}
    endpoints: set[tuple[str, int]] = set()
    raw_scales = section(normalized.get("scales", {}), "scales")
    for key, value in raw_scales.items():
        scale = section(value, key)
        enabled = flag(scale, "enabled", path=f"scales.{key}", default=True)
        try:
            device = load_scale(key, scale, profiles)
        except ValueError as error:
            if enabled:
                raise
            disabled_errors[key] = str(error)
            continue
        if not enabled:
            continue
        endpoint = (device.host, device.port)
        if endpoint in endpoints:
            raise ValueError(
                f"Весы «{key}»: этот адрес уже назначен другому устройству."
            )
        endpoints.add(endpoint)
        scales[key] = device
    scale_groups = load_scale_groups(
        section(normalized.get("scale_groups", {}), "scale_groups"), set(raw_scales)
    )
    return Settings(sources, profiles, scales, scale_groups, disabled_errors)


def secret(variable: str) -> str:
    value = os.environ.get(variable)
    if not value:
        raise ValueError(f"Не задана переменная окружения {variable}.")
    return value
