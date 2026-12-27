"""Зависимости результатов проверок от сохранённых настроек."""

from collections.abc import Mapping
from enum import StrEnum

from ..config import DEFAULT_SOURCE_ID

type Snapshot = Mapping[str, Mapping[str, object]]


class ScaleMapCheckStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    STALE = "stale"
    PENDING = "pending"


def _unchanged(
    old: Mapping[str, object],
    new: Mapping[str, object],
    ignore: tuple[str, ...] = (),
) -> set[str]:
    def signature(entry: object) -> dict | None:
        if not isinstance(entry, Mapping):
            return None
        return {k: v for k, v in entry.items() if k not in ignore}

    return {
        key
        for key, entry in new.items()
        if isinstance(entry, Mapping) and signature(entry) == signature(old.get(key))
    }


def current_checks(old: Snapshot, new: Snapshot) -> dict[str, set[str]]:
    """Ключи, для которых прежний результат ещё применим.

    Группы определяют выбор устройств, но не влияют на отдельную проверку.
    Переназначение ассортимента требует новой этикетки, связь остаётся прежней.
    """
    sources = _unchanged(old["sources"], new["sources"], ("title",))
    mappings = {
        key
        for key in _unchanged(old["mappings"], new["mappings"], ("title",))
        if isinstance(entry := new["mappings"][key], Mapping)
        and isinstance(source := entry.get("source"), str)
        and source in sources
    }
    profiles = set[str]()
    for key in _unchanged(old["profiles"], new["profiles"], ("title",)):
        entry = new["profiles"][key]
        if not isinstance(entry, Mapping):
            continue
        mapping = entry.get("mapping")
        if not isinstance(mapping, str) or mapping not in mappings:
            continue
        fields = new["mappings"][mapping]
        if isinstance(fields, Mapping) and fields.get("source") == (
            entry.get("source") or DEFAULT_SOURCE_ID
        ):
            profiles.add(key)
    scales = _unchanged(old["scales"], new["scales"], ("name", "profile"))
    labels = {
        key
        for key in _unchanged(old["scales"], new["scales"], ("name",))
        if isinstance(entry := new["scales"][key], Mapping)
        and isinstance(profile := entry.get("profile"), str)
        and profile in profiles
    }
    return {
        "source": sources,
        "mapping_sample": mappings,
        "profile": profiles,
        "scale": scales,
        "label": labels,
    }
