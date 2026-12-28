"""Подтверждённый импорт настроек и восстановление черновика при отказе."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from ..domain.validation import section
from .settings_service import SettingsService

type Tables = dict[str, dict[str, object]]


@dataclass(frozen=True)
class ImportReview:
    sources: Tables
    mappings: Tables
    profiles: Tables
    scales: Tables
    groups: Tables
    disabled_errors: Mapping[str, str]
    legacy: bool

    @classmethod
    def from_export(
        cls,
        version: int,
        canonical: Mapping[str, object],
        disabled_errors: Mapping[str, str],
    ) -> ImportReview:
        def tables(name: str) -> Tables:
            return {
                key: dict(section(value, f"{name}.{key}"))
                for key, value in section(canonical.get(name, {}), name).items()
            }

        return cls(
            tables("sources"),
            tables("mappings"),
            tables("profiles"),
            tables("scales"),
            tables("scale_groups"),
            disabled_errors,
            version == 1,
        )

    def apply(
        self, service: SettingsService, values: list[str], persist: Callable[..., None]
    ) -> None:
        sources = {key: dict(entry) for key, entry in self.sources.items()}
        scales = {key: dict(entry) for key, entry in self.scales.items()}
        before = service.pending.copy()
        try:
            expected = 2 * len(sources) + len(scales)
            if len(values) != expected:
                raise ValueError("Недостаточно учётных данных для импорта.")
            index = 0
            for entry in sources.values():
                username = values[index].strip()
                password = values[index + 1]
                index += 2
                entry["username_env"] = service.secret_ref(username, None)
                entry["password_env"] = service.secret_ref(password, None)
            for key, scale in scales.items():
                value = values[index]
                index += 1
                if not (1 <= len(value) <= 4 and value.isascii() and value.isdecimal()):
                    raise ValueError(
                        f"Пароль весов «{scale.get('name', key)}» должен "
                        "содержать от одной до четырёх цифр."
                    )
                scale["password_env"] = service.secret_ref(value, None)
            persist(
                reviewed_disabled=frozenset(self.disabled_errors),
                sources=sources,
                mappings=self.mappings,
                profiles=self.profiles,
                scales=scales,
                scale_groups=self.groups,
            )
        except Exception:
            service.pending = before
            raise
