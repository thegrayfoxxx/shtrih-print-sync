"""Рабочий снимок администратора и фиксация изменений после записи."""

from collections.abc import Mapping
from copy import deepcopy
from typing import Any, Protocol
from uuid import uuid4

from ..domain.validation import section
from .check_status import ScaleMapCheckStatus, current_checks


class SettingsStore(Protocol):
    def read(self) -> dict[str, object]: ...
    def save(
        self,
        data: Mapping[str, object],
        pending: Mapping[str, str],
        *,
        reviewed_disabled: frozenset[str],
    ) -> str | None: ...


class SettingsService:
    def __init__(self, storage: SettingsStore) -> None:
        self.storage = storage
        self.sources: dict[str, Any] = {}
        self.source_results: dict[str, str] = {}
        self.mappings: dict[str, Any] = {}
        self.profiles: dict[str, Any] = {}
        self.scales: dict[str, Any] = {}
        self.scale_groups: dict[str, Any] = {}
        self.pending: dict[str, str] = {}
        self.source_checked: set[str] = set()
        self.checked_profiles: set[str] = set()
        self.checked_scales: set[str] = set()
        self.checked_labels: set[str] = set()
        self.check_marks: dict[
            tuple[str, str], tuple[ScaleMapCheckStatus, str, str]
        ] = {}

    def canonical_settings(self, normalized: Mapping[str, object]) -> dict[str, Any]:
        """Канонический вид в памяти: sources, mappings и бизнес-профили."""
        return {
            "sources": section(normalized.get("sources", {}), "sources"),
            "mappings": section(normalized.get("mappings", {}), "mappings"),
            "profiles": section(normalized.get("profiles", {}), "profiles"),
            "scales": section(normalized.get("scales", {}), "scales"),
            "scale_groups": section(normalized.get("scale_groups", {}), "scale_groups"),
        }

    def load(self, normalized: Mapping[str, object]) -> None:
        data = self.canonical_settings(normalized)
        self.sources = data["sources"]
        self.mappings = data["mappings"]
        self.profiles = data["profiles"]
        self.scales = data["scales"]
        self.scale_groups = data["scale_groups"]
        self.source_results.clear()
        self.source_checked.clear()
        self.check_marks.clear()
        self.pending.clear()

        self.checked_profiles.clear()
        self.checked_scales.clear()
        self.checked_labels.clear()

    def secret_ref(self, value: str, previous: object) -> str:
        if not value.strip():
            if not isinstance(previous, str) or not previous:
                raise ValueError("Укажите учётные данные.")
            return previous
        if isinstance(previous, str) and previous in self.pending:
            self.pending[previous] = value
            return previous
        key = f"vault_{uuid4().hex}"
        self.pending[key] = value
        return key

    def save(
        self,
        *,
        reviewed_disabled: frozenset[str] = frozenset(),
        **changes: dict[str, Any],
    ) -> str | None:
        data: dict[str, Any] = {
            "sources": self.sources,
            "mappings": self.mappings,
            "profiles": self.profiles,
            "scales": self.scales,
            "scale_groups": self.scale_groups,
        }
        previous = data.copy()
        data.update(changes)
        storage_data = deepcopy(data)

        warning = self.storage.save(
            storage_data, self.pending.copy(), reviewed_disabled=reviewed_disabled
        )
        current = current_checks(previous, storage_data)
        self.source_checked.intersection_update(current["source"])
        self.checked_profiles.intersection_update(current["profile"])
        self.checked_scales.intersection_update(current["scale"])
        self.checked_labels.intersection_update(current["label"], self.checked_scales)
        for key in self.source_results.keys() - storage_data["sources"].keys():
            del self.source_results[key]
        for key in storage_data["sources"].keys() - current["source"]:
            self.source_results[key] = "Сохранённое подключение ещё не проверено."
        for (kind, key), (status, timestamp, _) in self.check_marks.items():
            if key not in current[kind] and status != ScaleMapCheckStatus.PENDING:
                self.check_marks[kind, key] = (
                    ScaleMapCheckStatus.STALE,
                    timestamp,
                    "Устарело",
                )
        self.sources = storage_data["sources"]
        self.mappings = storage_data["mappings"]
        self.profiles = storage_data["profiles"]
        self.scales = storage_data["scales"]
        self.scale_groups = storage_data["scale_groups"]
        self.pending.clear()
        return warning
