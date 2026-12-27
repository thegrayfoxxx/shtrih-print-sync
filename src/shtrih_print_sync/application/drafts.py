"""Редактируемые поля локальных настроек до проверки и подстановки значений."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, fields
from enum import Enum
from typing import Literal, Self


class Unset(Enum):
    VALUE = "unset"


UNSET = Unset.VALUE


@dataclass(kw_only=True, slots=True)
class _Draft:
    """Снимок формы. UNSET удаляет поле, пустые значения проверяет загрузчик."""

    _extra: dict[str, object] = field(default_factory=dict, init=False, repr=False)

    @classmethod
    def from_table(cls, table: Mapping[str, object]) -> Self:
        draft = cls()
        remaining = deepcopy(dict(table))
        for item in fields(draft):
            if item.init and item.name in remaining:
                setattr(draft, item.name, remaining.pop(item.name))
        draft._extra = remaining
        return draft

    def to_table(self) -> dict[str, object]:
        result = deepcopy(self._extra)
        for item in fields(self):
            value = getattr(self, item.name)
            if item.init and value is not UNSET:
                result[item.name] = deepcopy(value)
        return result


@dataclass(kw_only=True, slots=True)
class SourceDraft(_Draft):
    title: str | Unset = UNSET
    url: str | Unset = UNSET
    timezone: str | Unset = UNSET
    username_env: str | Unset = UNSET
    password_env: str | Unset = UNSET


@dataclass(kw_only=True, slots=True)
class ScaleDraft(_Draft):
    name: str | Unset = UNSET
    host: str | Unset = UNSET
    port: int | str | Unset = UNSET
    local_port: int | str | Unset = UNSET
    timeout: float | str | Unset = UNSET
    password_env: str | Unset = UNSET
    transport: str | Unset = UNSET
    profile: str | Unset = UNSET
    enabled: bool | Unset = UNSET
    batch_upload: bool | Unset = UNSET
    fast_load: bool | Unset = UNSET
    lookup_new_plu_only: bool | Unset = UNSET
    udp_read_retries: int | Unset = UNSET
    upload_descriptions: bool | Unset = UNSET
    upload_shelf_life: bool | Unset = UNSET
    verify_item_code: bool | Unset = UNSET
    verify_plu: bool | Unset = UNSET
    verify_messages: bool | Unset = UNSET


@dataclass(kw_only=True, slots=True)
class MappingDraft(_Draft):
    title: str | Unset = UNSET
    source: str | Unset = UNSET
    entity: str | Unset = UNSET
    plu: str | Unset = UNSET
    code: str | Unset = UNSET
    name: str | Unset = UNSET
    price: str | Unset = UNSET
    product_key: str | Unset = UNSET
    code_source: str | Unset = UNSET
    exchange_rule: str | Unset = UNSET
    description_field: str | Literal[False] | Unset = UNSET
    shelf_life_field: str | Literal[False] | Unset = UNSET
    shelf_life_unit_field: str | Unset = UNSET
    shelf_life_unit: str | Unset = UNSET
    prices: dict[str, object] | Unset = UNSET


@dataclass(kw_only=True, slots=True)
class ProfileDraft(_Draft):
    title: str | Unset = UNSET
    source: str | Unset = UNSET
    mapping: str | Unset = UNSET
    filter: str | Unset = UNSET
    long_names: str | Unset = UNSET
    selected_products: list[str] | Unset = UNSET
    excluded_products: list[str] | Unset = UNSET
    product_groups: list[str] | Unset = UNSET
    include_subgroups: bool | Unset = UNSET
    upload_zero_price: bool | Unset = UNSET
    allow_zero_price: bool | Unset = UNSET
    missing_price: str | Unset = UNSET
    missing_sku: str | Unset = UNSET
    multiple_sku: str | Unset = UNSET
    price_kind_title: str | Unset = UNSET
    prices: dict[str, object] | Unset = UNSET


def materialize_drafts(data: Mapping[str, object]) -> dict[str, object]:
    """Отвязать документ от редакторов, не затрагивая неизвестные разделы."""
    result = deepcopy(dict(data))
    legacy = result.get("source")
    if isinstance(legacy, SourceDraft):
        result["source"] = legacy.to_table()
    for key, draft_type in (
        ("sources", SourceDraft),
        ("mappings", MappingDraft),
        ("profiles", ProfileDraft),
        ("scales", ScaleDraft),
    ):
        tables = result.get(key)
        if isinstance(tables, Mapping):
            result[key] = {
                name: value.to_table() if isinstance(value, draft_type) else value
                for name, value in tables.items()
            }
    return result
